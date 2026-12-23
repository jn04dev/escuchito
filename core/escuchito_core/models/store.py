"""Where a model is found, and whether it is usable (plan 6.2; MOD-2, MOD-3, MOD-5, MOD-6).

The seam the rest of the core reads: ``SPEECH_MODEL_ID``, ``resolve(model_id, paths)``,
``health_check(paths, settings)`` and ``obsolete_repos()``, with the names and arguments
lane L03 fixed; lane L06 backs them with the catalogue (``catalog.json`` beside this
module). A model is installed when a file of the catalogue's size and sha256 is found in
the app's folder, ``<home>/models/<id>/``, or, for the speech model, read only in the
shared Hugging Face cache. Anything else is not installed, so ``health`` says so and a
backend that asks ``resolve`` reports itself unavailable, which keeps recordings queued
(MOD-6). Downloads are ``models.service``'s, and every write into ``<home>/models/`` is
``models.installer``'s (the downloader fills the partial file it opens) but two records any
reader may write: the check record (MOD-5, ``check_record``) and the failed load's record
(``load_record``).

Importable from anywhere (``settings`` imports it): standard library only, and nothing
heavy at module level.
"""
from __future__ import annotations

import errno
import json
import logging
import os
import re
import stat
from importlib import resources
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

from . import check_record

log = logging.getLogger(__name__)

# The catalogue id of the one speech model (C6, ENG-8, ENG-9). ``settings`` writes it
# into ``model`` when it loads a 0.2.10 file (MIG-3); L06 uses it as that entry's id.
SPEECH_MODEL_ID = "parakeet-ultra-Q8_0"
# The speaker models' ids (SPK-14, MOD-7), for the speaker lanes' calls to ``resolve``.
# Every id is the file's name without its extension, as ENG-8 records the speech model.
DIARIZATION_MODEL_ID = "Nemotron-3-Diarization-Q8_0"
SEGMENTATION_MODEL_ID = "sherpa-onnx-pyannote-segmentation-3-0"
VOICEPRINT_MODEL_ID = "3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced"


# The catalogue file; None is the one shipped beside this module. Tests put a catalogue of
# small stand-in files here, the way the real-home tests inject their default paths.
CATALOGUE_FILE: Optional[Path] = None


class CatalogueError(ValueError):
    """The catalogue cannot be read, or an entry breaks MOD-2's shape."""


class ModelError(ValueError):
    """A download or a model file cannot be used; the message says why."""


def catalogue() -> dict:
    """The model catalogue (MOD-2): ``{"models": [entry, ...], "obsolete": [repo, ...]}``.
    Raises ``CatalogueError`` when it cannot be read: nothing acts on a guess."""
    try:
        if CATALOGUE_FILE is None:
            text = resources.files(__package__).joinpath("catalog.json").read_text(encoding="utf-8")
        else:
            text = Path(CATALOGUE_FILE).read_text(encoding="utf-8")
        doc = json.loads(text)
    except (OSError, ValueError) as exc:
        raise CatalogueError(f"the model catalogue cannot be read: {exc}") from exc
    return _checked(doc)


# MOD-2's nine fields: the host and the delivery hosts it redirects to, repository or
# release, file name, size, sha256, licence, the notice its licence requires, and whether
# it is an archive to extract.
NINE_FIELDS = ("host", "delivery_hosts", "repository", "file", "size", "sha256", "licence",
               "notice", "archive")
KINDS = ("speech", "diarization", "segmentation", "voiceprint")
# Plain http is allowed to loopback only, which is where the lane's tests serve stand-ins.
LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*")
_SHA256 = re.compile(r"[0-9a-f]{64}")


def _checked(doc: Any) -> dict:
    if not (isinstance(doc, dict) and isinstance(doc.get("models"), list)
            and isinstance(doc.get("obsolete"), list)):
        raise CatalogueError("the catalogue needs a list of models and an obsolete list")
    if not all(isinstance(repo, str) and repo.count("/") == 1 for repo in doc["obsolete"]):
        raise CatalogueError("an obsolete entry that is not an org/name repository")
    ids = [_checked_entry(entry) for entry in doc["models"]]
    if len(set(ids)) != len(ids):
        raise CatalogueError("the same model id is listed twice")
    return doc


def _checked_entry(e: Any) -> str:
    def need(ok: Any, what: str) -> None:
        if not ok:
            name = e.get("id") if isinstance(e, dict) else None
            raise CatalogueError(f"catalogue entry {name!r}: {what}")

    need(isinstance(e, dict), "not an object")
    missing = [f for f in ("id", "kind", "url") + NINE_FIELDS if f not in e]
    need(not missing, "missing " + ", ".join(missing))
    need(isinstance(e["id"], str) and _NAME.fullmatch(e["id"]), "an id that is not a plain name")
    need(e["kind"] in KINDS, "an unknown kind")
    need(all(isinstance(e[f], str) and e[f] for f in ("host", "repository", "licence", "notice")),
         "an empty host, repository, licence or notice")
    need(isinstance(e["file"], str) and _NAME.fullmatch(e["file"]), "a file name that is not a plain name")
    hosts = e["delivery_hosts"]
    need(isinstance(hosts, list) and hosts and all(isinstance(h, str) and h for h in hosts),
         "no delivery hosts")
    need(type(e["size"]) is int and e["size"] > 0, "a size that is not a positive whole number")
    need(isinstance(e["sha256"], str) and _SHA256.fullmatch(e["sha256"]),
         "a sha256 that is not 64 lowercase hex digits")
    try:
        url = urlsplit(e["url"]) if isinstance(e["url"], str) else None
    except ValueError:  # a bracket out of place: not a URL at all
        url = None
    need(url, "a url that cannot be read")
    need(url.scheme == "https" or (url.scheme == "http" and e["host"] in LOOPBACK),
         "a url that is not https (plain http only to loopback)")
    need(url.hostname == e["host"].lower(), "a url on another host than the entry's")
    need(url.path.endswith("/" + e["file"]), "a url that does not end in the file")
    need(type(e["archive"]) is bool, "archive that is not true or false")
    need(type(e.get("shared_cache", False)) is bool, "shared_cache that is not true or false")
    if e.get("shared_cache"):
        need(e["repository"].count("/") == 1, "a shared-cache entry whose repository is not org/name")
    need("revision" not in e or (isinstance(e["revision"], str) and _NAME.fullmatch(e["revision"])),
         "a revision that is not a plain name")
    if not e["archive"]:
        need("extract" not in e, "extract on a file that is not an archive")
        return e["id"]
    extract = e.get("extract")
    need(isinstance(extract, dict) and isinstance(extract.get("files"), list) and extract["files"],
         "an archive with nothing to extract")
    names = []
    for item in extract["files"]:
        member = item.get("member") if isinstance(item, dict) else None
        parts = member.split("/") if isinstance(member, str) else [""]
        need(all(p and p not in (".", "..") for p in parts) and _NAME.fullmatch(parts[-1]),
             f"an archive member outside its folder: {member!r}")
        need(type(item.get("size")) is int and item["size"] >= 0
             and isinstance(item.get("sha256"), str) and _SHA256.fullmatch(item["sha256"]),
             f"an archive member without a size and sha256: {member!r}")
        names.append(parts[-1])
    need(len(set(names)) == len(names), "two archive members with one name")
    need(extract.get("use") in names, "an archive whose use is not one of its files")
    return e["id"]


class UnknownModel(KeyError):
    """No catalogue entry has this id."""


def entry(model_id: str) -> dict:
    """The catalogue entry ``model_id``; ``UnknownModel`` when there is none."""
    for item in catalogue()["models"]:
        if item["id"] == model_id:
            return item
    raise UnknownModel(model_id)


# The ids ``resolve`` was asked for that the catalogue does not list, logged once each.
_UNLISTED: set = set()


def resolve(model_id: str, paths: Any) -> Optional[Path]:
    """The checked file of catalogue model ``model_id``, or None when it is not
    installed (absent, a broken symlink, a size or sha256 that does not match).
    ``paths`` is the core's ``config.Paths``; with no home (None) nothing is installed.
    When the catalogue cannot be read nothing can be checked, so nothing is installed
    and recordings stay queued (MOD-6); ``health_check`` says why. An id the catalogue
    does not list (a settings file naming another model) is not installed either."""
    try:
        item = entry(model_id)
    except CatalogueError:
        log.warning("no model can be checked: the catalogue cannot be read", exc_info=True)
        return None
    except UnknownModel:
        if model_id not in _UNLISTED:  # the worker asks every tick: once per id is enough
            _UNLISTED.add(model_id)
            log.warning("the model %r is not in the catalogue, so it is not installed", model_id)
        return None
    _where, path, _problem = _find(item, paths)
    return path


def status(model_id: str, paths: Any) -> dict:
    """Whether ``model_id`` is installed and where it was found (MOD-4), or why the file
    found is refused (SAT-7): ``{"id", "installed", "where", "path", "problem"}``, with
    ``where`` ``"app"`` (``<home>/models/``), ``"shared cache"`` or None, and ``problem``
    None or a sentence naming the refused file."""
    where, path, problem = _find(entry(model_id), paths)
    return {"id": model_id, "installed": path is not None, "where": where,
            "path": None if path is None else str(path), "problem": problem}


def downloaded(model_id: str, paths: Any) -> int:
    """Bytes of ``model_id`` downloaded so far by an unfinished download (0 when none, or
    when it would be reached through a link: the download never writes through one)."""
    path = partial_path(entry(model_id), paths)
    if link_below(paths.models_dir, path) is not None:
        return 0
    try:
        info = os.lstat(path)
    except OSError:
        return 0
    return info.st_size if stat.S_ISREG(info.st_mode) else 0


def folder(item: dict, paths: Any) -> Path:
    """The model's own folder in the home: ``<home>/models/<id>/``."""
    return paths.models_dir / item["id"]


def partial_path(item: dict, paths: Any) -> Path:
    """Where an unfinished download of ``item`` is kept, to be resumed (MOD-4)."""
    return folder(item, paths) / (item["file"] + ".partial")


def _target(item: dict) -> tuple:
    """The name, size and sha256 of the file a model is loaded from: the downloaded file,
    or for an archive the extracted file its ``use`` names."""
    if not item["archive"]:
        return item["file"], item["size"], item["sha256"]
    use = next(f for f in item["extract"]["files"] if f["member"].rsplit("/", 1)[-1] == item["extract"]["use"])
    return item["extract"]["use"], use["size"], use["sha256"]


def _find(item: dict, paths: Any) -> tuple:
    """``(where, path, problem)`` for the first candidate file that passes its check. The
    app's own copy is never reached through a link (a link there is its problem). A
    candidate that is absent, or a link that leads nowhere (broken, or a loop), counts as
    not there (MOD-3); one that cannot be read is that candidate's problem, never an
    exception, so one bad file cannot take ``health`` or ``models.list`` down (MOD-6)."""
    if paths is None:
        return None, None, None
    name, size, sha256 = _target(item)
    problem = None
    for where, path in _candidates(item, paths, name):
        app = where == "app"
        link = link_below(paths.models_dir, path) if app else None
        if link is not None:
            why = "it is a link" if link == path else f"{link} is a link"
            problem = problem or f"{path} failed its check: {why}, which the app does not follow"
            continue
        try:
            why = failed_check(path, size, sha256, paths.models_dir / item["id"], follow=not app)
        except OSError as exc:
            if exc.errno in _ABSENT:
                continue
            problem = problem or f"{path} could not be read: {exc.strerror or exc}"
            continue
        if why is None:
            return where, path, None
        problem = problem or f"{path} failed its check: {why}"
    return None, None, problem


# Errors that mean a candidate is not there: absent, under a file, or a link that leads
# nowhere (broken or a loop).
_ABSENT = frozenset({errno.ENOENT, errno.ENOTDIR, errno.ELOOP})


def link_below(root: Path, path: Path) -> Optional[Path]:
    """The first link on the way to ``path``: ``root`` (``<home>/models``) itself, then each
    part below it, each read with ``lstat``, never followed; None when there is none. The
    home and the folders above it are used as found. With it no model file of the app's own
    is read, and nothing under ``<home>/models/`` is written or removed, through a link."""
    here = Path(root)
    if os.path.islink(here):
        return here
    for part in Path(path).relative_to(root).parts:
        here = here / part
        if os.path.islink(here):
            return here
    return None


def shared_cache(environ=None, home=None) -> Path:
    """The shared Hugging Face cache (MOD-3): ``HF_HUB_CACHE`` when set, with ``~``
    expanded, else ``~/.cache/huggingface/hub``. The one resolver: AUD-8's removal action
    reads it too (``storage_service.cache_root``, which also refuses a relative value), so
    the model store and the removal name the same folder. ``environ`` and ``home`` stand in
    for the process's in tests. Read only, except by that action."""
    value = (os.environ if environ is None else environ).get("HF_HUB_CACHE")
    if value:
        return Path(value).expanduser()
    return Path(home or Path.home()) / ".cache" / "huggingface" / "hub"


def _candidates(item: dict, paths: Any, name: str):
    """Where a model may be, in order: the app's own copy in ``<home>/models/<id>/``, then,
    for an entry marked ``shared_cache``, its repository's snapshot in the shared cache
    (``models--<org>--<name>/snapshots/<revision>/<file>``): only the catalogue's
    ``revision`` when the entry names one, since another revision there is another tool's
    download, not this model; every snapshot when it names none."""
    yield "app", paths.models_dir / item["id"] / name
    if item.get("shared_cache"):
        snapshots = shared_cache() / ("models--" + item["repository"].replace("/", "--")) / "snapshots"
        try:
            revisions = [item["revision"]] if "revision" in item else sorted(os.listdir(snapshots))
        except OSError:
            return
        for revision in revisions:
            yield "shared cache", snapshots / revision / item["file"]


def failed_check(path: Path, size: int, sha256: str, record_dir: Path, *,
                 follow: bool = True) -> Optional[str]:
    """Why the file at ``path`` is refused, or None when it passes. With ``follow`` (the
    shared cache) a link is followed, so a broken one raises ``FileNotFoundError`` and
    counts as absent (MOD-3); without it (the app's own files) a link is refused."""
    info = os.stat(path, follow_symlinks=follow)
    if stat.S_ISLNK(info.st_mode):
        return "it is a link, which the app does not follow"
    if not stat.S_ISREG(info.st_mode):
        return "it is not a file"
    if info.st_size != size:
        return "its size differs from the catalogue's"
    digest = check_record.digest(path, info, record_dir, follow)
    if digest is None:
        return "it kept changing while it was being checked"
    if digest != sha256:
        return "its sha256 differs from the catalogue's"
    return None


def health_check(paths: Any, settings: Any) -> dict:
    """One ``health`` check for the speech model in ``settings.model``, in the shape
    every ``health`` check has: ``{"id", "status", "detail"}``, with ``status`` one of
    ``ok``, ``warning`` or ``error``. It replaces the MLX cache check of 0.2.10: ``ok`` names
    the checked file and where it was found, ``warning`` says no model is installed, and
    ``error`` says why the file found was refused, or that the worker's last load of it
    failed (``load_record``; MOD-6, W18)."""
    try:
        found = status(settings.model, paths)
    except CatalogueError as exc:
        return {"id": "model", "status": "error", "detail": f"{exc}; recordings wait until it can"}
    if found["installed"]:
        from . import load_record

        failed = load_record.failure(paths, settings.model, Path(found["path"]))
        if failed is not None:
            return {"id": "model", "status": "error",
                    "detail": f"{found['path']} ({found['where']}) failed to load ({failed}); recordings "
                              f"wait until it loads: it is tried again every 10 minutes, at once when the "
                              f"file changes, and when the worker restarts"}
        return {"id": "model", "status": "ok", "detail": f"{found['path']} ({found['where']})"}
    if found["problem"]:
        return {"id": "model", "status": "error",
                "detail": f"{found['problem']}; recordings wait until the model is downloaded again"}
    return {"id": "model", "status": "warning",
            "detail": "The speech model is not installed; recordings wait until it is"}


def obsolete_repos() -> list[str]:
    """The shared-cache repositories AUD-8's removal action may remove, and no other: the
    catalogue's obsolete list, the repositories 0.2.10 downloaded (MOD-2). A fresh list each
    call. Raises ``CatalogueError`` when the catalogue cannot be read, so the removal aborts."""
    return list(catalogue()["obsolete"])
