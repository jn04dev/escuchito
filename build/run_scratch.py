#!/usr/bin/env python3
"""Run a build of Escuchito only in a scratch home (PD-5's outer layer, plan L14 and 10.2).

The core refuses the real home itself unless it runs as a frozen build at a plain version
(``real_home_guard``). That exception is how the installed release opens the user's data
(A7), so a release build under test passes the core's guard: for it, this launcher is the
only layer, and A2 starts every SAT through it. It checks the environment, then runs the
command in its place (``exec``), so the command gets the checked environment and its
signals directly.

Each folder is read once, at this boundary: ``~`` expanded, made absolute and resolved, as
the guard resolves it. That one form is the one checked, walked and passed on, so the
command gets absolute folders even from a relative or ``~`` value. It is compared by text
and on disk (``disk_bounds``: a ``/.vol`` or ``/.nofollow`` spelling is caught, FADV-1).

It refuses, with exit 2 and before anything runs:

* an unset or empty ``ESCUCHITO_HOME`` or ``ESCUCHITO_TRANSCRIPTS_DIR``;
* either one at or under a protected path: the core's guard is called on each, so the
  default home, the default transcripts folder and the fixed real defaults are compared
  as the guard compares (resolved, by path parts, case and Unicode folded); this file
  names none of them (plan 5.2 item 5; deferred row D4);
* either one at or under V1's home, which the core names only in ``supervisor``, or at or
  under the real shared model cache;
* a ``transcripts_dir`` saved in the scratch home's ``settings.json`` that the kernel, as
  given, does not take to ``ESCUCHITO_TRANSCRIPTS_DIR``'s folder (plan 5.1, X2; R29-7), or the same
  checks (``checked_folder``) refuse: the saved value beats the variable, so a copied
  profile could otherwise publish into a real folder;
* an ``HF_HUB_CACHE`` at or under the real shared model cache, which no SAT may change,
  or at or under a protected path or V1's home, checked as the home is, before it is walked;
* a home, export folder, cache or saved folder that holds a protected path, V1's home or
  the shared cache, before its walk would list it;
* a link anywhere inside the home, the export folder or the cache that resolves to or
  under a protected path or V1's home, as the guard compares, or under the real shared
  cache (a model download into the home's ``models/`` would change it): a release core
  would write through it. A link to a folder that holds one of them is refused too; a
  link to any other folder is walked into as the root is, each folder once, so a cycle of
  links ends. A link that stays inside the scratch copy, or leads anywhere else (a model
  file kept outside the cache), passes;
* a file in the home (a link's target too) with more than one name, a hard link that may
  share a protected file's inode, which the core would change in place;
* a watch folder saved in the scratch home's ``settings.json`` that the same checks
  refuse, its links included, or a saved ``watch_folders`` that is not a list of folders:
  the core imports audio from each, so a copied profile could otherwise read a real one;
* a ``settings.json`` that is a link or not a file, checked before it is read;
* a store in the home (a copied profile's), read only, that holds a device claim, or whose
  ``sessions.transcript_path`` rows name a link, or, as given, a file outside the home and the
  export folder.

``HF_HUB_CACHE`` is set to the scratch copy ``--hf-cache`` names unless it is set already;
with neither, to ``hf-cache`` beside the home, so the core never reads the real cache.

    ESCUCHITO_HOME=<scratch>/home ESCUCHITO_TRANSCRIPTS_DIR=<scratch>/transcripts \\
        python3 build/run_scratch.py [--hf-cache <scratch copy>] -- <command> [<arg> ...]

A packaged app is started by its executable, not by ``open``: ``open`` passes no
environment, and LaunchServices would start the app with the real home.
"""
from __future__ import annotations

import argparse
import errno
import json
import os
import pwd
import stat
import sys
from pathlib import Path
from typing import Mapping, Optional, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import copied_store  # noqa: E402 - build/copied_store.py
import disk_bounds  # noqa: E402 - build/disk_bounds.py
from escuchito_core import real_home_guard, supervisor  # noqa: E402 - this checkout's core
from escuchito_core.config import ENV_HOME, ENV_TRANSCRIPTS, STORE_FILENAME  # noqa: E402
from escuchito_core.settings import settings_path  # noqa: E402

ENV_HF_CACHE = "HF_HUB_CACHE"
# The shared cache's default under a home folder, as ``models.store.shared_cache`` reads
# it when HF_HUB_CACHE is unset (MOD-3).
_SHARED_CACHE = Path(".cache", "huggingface", "hub")


class Refused(Exception):
    """The environment could reach a real home, a real export folder or the real cache."""


def _account() -> Path:
    # The account's home as the user database records it, not $HOME (the guard's reason).
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def _both_homes(relative: Path) -> list[Path]:
    return [Path.home() / relative, _account() / relative]


def _v1_homes() -> list[Path]:
    v1 = supervisor._V1_HOME  # V1's home, as the core names it; expanded with $HOME
    try:
        return [v1, _account() / v1.relative_to(Path.home())]
    except ValueError:
        return [v1]


def _within(path: str, bounds: Sequence[Path], *, holding: bool = False) -> Optional[Path]:
    """The first bound that ``path`` equals or lies under (with ``holding``, also one that
    lies under ``path``), by text and on disk (``disk_bounds.within``), or ``Refused``."""
    try:
        return disk_bounds.within(path, bounds, holding=holding)
    except (OSError, RuntimeError, ValueError) as exc:  # ValueError: a NUL
        raise Refused(f"{path!r} cannot be resolved ({exc})") from None


def _normal(name: str, value: str) -> str:
    """The one form of a folder that is checked, walked and returned: ``~`` expanded, made
    absolute and resolved, as the guard resolves it. A value it cannot resolve is refused."""
    try:
        return str(real_home_guard._resolve(value))
    except (OSError, RuntimeError, ValueError) as exc:  # ValueError: a NUL
        raise Refused(f"{name} {value!r} cannot be resolved ({exc})") from None


def _check_folder(name: str, value: str, *, link: bool = False) -> None:
    try:
        real_home_guard.refuse_real_home(value, what="link" if link else name)
    except real_home_guard.RealHomeRefused as exc:
        raise Refused(f"{name}: {exc}") from None
    v1 = _within(value, [*_v1_homes(), *real_home_guard.protected_paths()])  # on disk too, a link by its target
    if v1 is not None:
        held = "holds the link " if link else ""
        raise Refused(f"{name} {held}{value}, which is or lies under V1's home or a protected path, {v1}. "
                      "Set it to a scratch folder.")


def _check_off_cache(name: str, path: str, advice: str) -> None:
    real = _within(path, _both_homes(_SHARED_CACHE))
    if real is not None:
        raise Refused(f"{name} {path} is or lies under the shared model cache {real}. {advice}")


def _check_link(name: str, link: str) -> None:
    """A link is refused as its root would be; a link to a folder also when that folder
    holds a protected path, V1's home or the shared cache, which the walk into it would
    otherwise reach; and any link that is or lies under the shared cache (Q7)."""
    _check_folder(name, link, link=True)
    folder = os.path.isdir(link)
    held = _within(link, [*real_home_guard.protected_paths(), *_v1_homes()], holding=True) if folder else None
    if held is not None:
        raise Refused(f"{name} holds the link {link} to a folder that holds {held}, a protected path or "
                      "V1's home. Link only to folders clear of them.")
    real = _within(link, _both_homes(_SHARED_CACHE), holding=folder)
    if real is not None:
        raise Refused(f"{name} holds the link {link}, which is, lies under or holds the shared model cache {real}. "
                      "Make the scratch copy of the files themselves (cp -c), not of links to them.")


def _check_links(name: str, root: str, *, one_name: Optional[str] = None, given: Optional[str] = None) -> None:
    """Every link under ``root``, at any depth, checked as the root is (``_check_link``). A
    root that holds a protected path, V1's home or the shared cache is refused before
    anything is listed (``given`` too, the root as given, also walked), even one the kernel
    cannot list. A link to a folder that passes is walked into as well, as a folder of the root is;
    each folder is walked once, by its device and inode, so a cycle of links ends. A
    folder that cannot be listed is refused, since its links would go unchecked. With
    ``one_name`` (what a second name risks there, ``_IN_PLACE`` or ``_OVERWRITTEN``), every
    file reached must have one name (``_check_one_name``)."""
    held = _within(given or root, [*real_home_guard.protected_paths(), *_v1_homes(), *_both_homes(_SHARED_CACHE)],
                   holding=True)
    if held is not None:  # refused before the walk, which would list it
        raise Refused(f"{name}: {given or root} holds {held}, a protected path, V1's home or the shared model cache, "
                      "which its walk would list. Use a scratch folder clear of them.")
    walked: set[tuple[int, int]] = set()
    pending = [f for f in dict.fromkeys((root, os.path.expanduser(given or root))) if os.path.isdir(f)]
    while pending:
        folder = pending.pop()
        try:
            here = os.stat(folder)
            if (here.st_dev, here.st_ino) in walked:
                continue
            walked.add((here.st_dev, here.st_ino))
            with os.scandir(folder) as listing:
                entries = sorted(listing, key=lambda entry: entry.name, reverse=True)
        except OSError as exc:
            raise Refused(f"{name}: {folder} cannot be listed ({exc.strerror}), so its links are unchecked") from None
        for entry in entries:
            path = os.path.join(folder, entry.name)
            if entry.is_symlink():
                _check_link(name, path)
                if os.path.isdir(path):
                    pending.append(path)
                    continue
            elif entry.is_dir(follow_symlinks=False):
                pending.append(path)
                continue
            if one_name:
                _check_one_name(name, path, one_name)


def checked_folder(name: str, value: str, advice: str, *, one_name: Optional[str] = None) -> str:
    """The one check of every folder the launcher accepts (the two environment folders, the
    cache, the saved export and watch folders, a place a tool writes), labelled ``name``:
    its one form (``_normal``), refused at or under a protected path, V1's home or the
    shared cache (``advice`` says what to do), or holding one, before its walk; then its
    links (``_check_links``, with ``one_name``). Returns the form checked."""
    path = _normal(name, value)  # value checked as given too: resolve() takes a ".." after /.vol as text
    _check_folder(name, value)
    _check_off_cache(name, value, advice)
    _check_links(name, path, one_name=one_name, given=value)
    return path


# What a file with a second name risks where it is found, and what to do about it.
_IN_PLACE = "which the core would change in place. Copy the files themselves (cp -c), not links to them."
_OVERWRITTEN = "which a tool writing there would change too. Remove it, or copy it with cp -c, before the run."
# For a final name a tool renames over and never writes in place (``--fixture-out``).
REPLACED = ("which the tool would replace by a rename, not change; it is refused all the same, since that name "
            "may be a protected file's. Remove it before the run.")


def _check_one_name(name: str, path: str, risk: str) -> None:
    """A file reached in the home or in a place a tool writes (a link's target too) must
    have one name: another name (a hard link, ``cp -al``, ``ln``) may be a protected home's
    file, sharing its inode, so changing this file changes that one (the store migrated in
    place, a log truncated). ``risk`` says which, and what to do."""
    try:
        info = os.stat(path)
    except FileNotFoundError:
        return  # nothing there yet, or a dangling link whose target's place was checked as the link was
    except OSError as exc:
        raise Refused(f"{name}: {path} cannot be checked ({exc.strerror})") from None
    if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
        raise Refused(f"{name}: {path} is a file with {info.st_nlink} names (hard links), so it may share the "
                      f"inode of a file in a protected home, {risk}")


def _saved_settings(home: str) -> dict:
    """The settings saved in the home's ``settings.json`` (empty when there is none). The
    file is checked first, without following it: a link, or anything but a file, is
    refused unread."""
    path = settings_path(home)
    try:
        mode = os.lstat(path).st_mode
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return {}
        raise Refused(f"{path} cannot be checked ({exc.strerror}), so its saved folders are unchecked") from None
    if stat.S_ISLNK(mode) or not stat.S_ISREG(mode):
        raise Refused(f"{path} is a link or not a file; the scratch home's settings must be a file of its own.")
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Refused(f"{path} cannot be read ({exc}), so its saved folders are unchecked") from None
    if not isinstance(saved, dict):
        raise Refused(f"{path} is not a settings object, so its saved folders are unchecked")
    return saved


def _saved_watch_folders(saved: dict, path) -> list[str]:
    """The watch folders saved in ``settings.json``: the core imports audio from each. A
    value that is not a list of folders is refused, since it would go unchecked."""
    folders = saved.get("watch_folders", [])
    if not isinstance(folders, list) or not all(isinstance(f, str) and f for f in folders):
        raise Refused(f"the watch_folders saved in {path} is not a list of folders, so it is unchecked")
    return folders


def _check_store(home: str, folders: Sequence[str]) -> None:
    """A store in the home (a copied profile's) is read, read only (``copied_store``). It must
    hold no device claim (any value under ``copied_store.CLAIM_KEYS``): the supervisor
    connects to the pendant it names, and a drain deletes its copy (plan 5.1, ruling
    R29-1). Each ``sessions.transcript_path`` must lie in the home or one of ``folders``
    (the export folder) and be no link (``disk_bounds.row_in``): a rename moves the file a row
    names, and names it beside the row, through frozen code with no guard. A store with
    neither table passes; one that cannot be read is refused, since its rows would go
    unchecked."""
    store = Path(home) / STORE_FILENAME
    if not store.is_file():
        return
    try:
        claim, rows = copied_store.read(store)
    except copied_store.Unreadable as exc:
        raise Refused(str(exc)) from None
    if claim:
        raise Refused(f"{store} holds a device claim (meta {', '.join(sorted(set(map(str, claim))))}), so the core "
                      "could connect to that pendant. Remove the claim from the copy first (delete those rows).")
    outside = [row for row in rows if not disk_bounds.row_in(row, [Path(home), *map(Path, folders)])]
    if outside:
        where = os.path.dirname(outside[0]) if isinstance(outside[0], str) else repr(outside[0])
        raise Refused(f"{store} holds {len(outside)} transcript_path row(s) outside the scratch home and export "
                      f"folder (the first in {where}); a rename would move that file. Rewrite or remove those rows "
                      "in the copy first.")


def scratch_env(environ: Mapping[str, str], *, hf_cache: Optional[str] = None) -> dict[str, str]:
    """The environment to run with, its three folders in the one form that was checked
    (``_normal``), or ``Refused`` naming the first fault."""
    env = dict(environ)
    for name in (ENV_HOME, ENV_TRANSCRIPTS):
        if not env.get(name):
            raise Refused(f"{name} is not set. Set {ENV_HOME} and {ENV_TRANSCRIPTS} to scratch folders.")
    env[ENV_HOME] = checked_folder(ENV_HOME, env[ENV_HOME], "Set it to a scratch folder.", one_name=_IN_PLACE)
    env[ENV_TRANSCRIPTS] = checked_folder(ENV_TRANSCRIPTS, env[ENV_TRANSCRIPTS], "Set it to a scratch folder.")
    cache = env.get(ENV_HF_CACHE) or hf_cache or str(Path(env[ENV_HOME]).parent / "hf-cache")
    env[ENV_HF_CACHE] = checked_folder(ENV_HF_CACHE, cache, "Point it at a scratch copy (--hf-cache).")
    saved = _saved_settings(env[ENV_HOME])  # read only once the home and its links have passed
    path = settings_path(env[ENV_HOME])
    export = saved.get("transcripts_dir")
    if isinstance(export, str) and export:  # where the core publishes: the saved value beats the variable
        checked_folder(f"the transcripts_dir saved in {path}", export, "Rewrite it in the copy.")
        if not disk_bounds.same(export, env[ENV_TRANSCRIPTS]):  # R29-7
            raise Refused(f"the transcripts_dir saved in {path}, {export!r}, is not {ENV_TRANSCRIPTS} "
                          f"{env[ENV_TRANSCRIPTS]}. Rewrite it to that folder in the copy (plan 5.1).")
    for folder in _saved_watch_folders(saved, path):  # where the core reads audio from
        checked_folder(f"a watch folder saved in {path}", folder, "Rewrite it in the copy.")
    _check_store(env[ENV_HOME], [env[ENV_TRANSCRIPTS]])
    return env


def checked_output(name: str, value: str, *, risk: str = _OVERWRITTEN) -> str:
    """A place a scratch tool writes, a folder or a file (``name`` labels it): its one form
    (``_normal``), or ``Refused`` when it is or lies under a protected path, V1's home or
    the real shared cache; as an existing folder, holds a link that leads to one (the walk
    of the export folder) or a file with a second name; or, as an existing file, has a
    second name itself. A tool overwrites what it finds there, and a hard link would carry
    the write into a protected file (RG2C-1); ``risk`` words the refusal of a file target
    with a second name (``REPLACED`` for one the tool only renames over). Call it before
    creating anything."""
    path = checked_folder(name, value, "Write to a scratch folder.", one_name=_OVERWRITTEN)
    _check_one_name(name, path, risk)  # a file target itself; a folder or a new place passes
    return path


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="run_scratch.py", description=__doc__.split("\n\n")[0])
    parser.add_argument("--hf-cache", help="the scratch copy of the model cache, when HF_HUB_CACHE is unset")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="-- then the command to run")
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("give the command to run after --")
    try:
        env = scratch_env(os.environ, hf_cache=args.hf_cache)
    except Refused as exc:
        print(f"run_scratch: refused: {exc}", file=sys.stderr)
        return 2
    print(f"run_scratch: {ENV_HOME}={env[ENV_HOME]} {ENV_TRANSCRIPTS}={env[ENV_TRANSCRIPTS]} "
          f"{ENV_HF_CACHE}={env[ENV_HF_CACHE]}", file=sys.stderr, flush=True)
    try:
        os.execvpe(command[0], command, env)
    except OSError as exc:
        print(f"run_scratch: cannot run {command[0]}: {exc}", file=sys.stderr)
        return 127


if __name__ == "__main__":
    sys.exit(main())
