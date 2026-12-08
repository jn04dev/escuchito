#!/usr/bin/env python3
"""Check what is inside a built app or frozen core that must not be (MOD-1, REM-4, SAT-19, SAT-22).

* MOD-1: no speech or speaker model. A file is refused by its kind (a weights suffix), by
  a catalogue model's file name, or, renamed, by a catalogue model's size and sha256. The
  catalogue's files are each entry's download and, for an archive, every file its
  ``extract.files`` lists (the model ``extract.use`` names among them). By its content
  too: a file that starts as a GGUF model does, under any name; a ZIP under any name has
  its members checked; and an archive of any kind (ZIP, gzip, bzip2, xz, zstd, 7z, tar)
  outside the frozen core's import root (``_internal``, where the vendored ffmpeg sits
  too) is refused, since a re-packed model would hide in one. An ONNX file has no header
  to tell it by, so a renamed one that is not the catalogue's is not found.
* REM-4: no package of the old engine or the local summary model, nor one only they
  needed: no folder or ``.dist-info`` of one, and no module of one in the frozen archive.
* SAT-22: no name holding "mlx", as ``find Escuchito.app -iname "*mlx*"`` would show.
* A symbolic link that loops or leads out of the checked tree is refused; one that stays
  inside is checked as what it leads to, under its own name (a removed package's folder,
  a loose module of one, a model's bytes). A folder link is also walked under its own
  name, so each file it exposes is checked at the path the frozen core imports it from
  (``_internal -> payload`` makes ``payload/requests.py`` the module ``requests``); one to
  a folder that holds it (a cycle) is refused, not walked.
* SAT-19: no ``escuchito_core.jev`` in the frozen archive (0.2.10 is the known positive).
* A loose ``.py``, ``.pyc`` or extension module under the frozen core's import root
  (``_internal``, or its ``lib-dynload``) gets the archive's module check, by the module
  it holds: the frozen core can import it from there.
* The members of every bundled ZIP (PyInstaller's ``base_library.zip``, or any ``.zip``,
  ``.egg`` or ``.whl``, from which Python can import) get the module, package and model
  checks; a ZIP that cannot be read is a problem.

``build/package_core.py`` runs it on the frozen core and ``build/package_mac.py`` on the
app. Reading the frozen archive needs PyInstaller (the build environment has it); an
archive that cannot be read is a problem, not a pass.

    python3 build/bundle_check.py <Escuchito.app or a frozen core folder>   # exit 0 or 1
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import zipfile
import zlib
from pathlib import Path
from typing import BinaryIO, Callable, Iterable, Optional, Sequence

CATALOGUE = Path(__file__).resolve().parents[1] / "core" / "escuchito_core" / "models" / "catalog.json"
CORE_EXE = "escuchito-core"
# The old engine's name: no file, folder or module name may hold it (SAT-22, REM-4).
OLD_ENGINE = "mlx"
# REM-4's other packages and those only they needed (T0-3, and the old pins' dependency
# closure: regex, requests with urllib3, idna, certifi and charset_normalizer, filelock,
# fsspec, yaml), by import or distribution name.
REMOVED = frozenset({
    "numba", "llvmlite", "scipy", "tiktoken", "transformers", "tokenizers", "safetensors",
    "sentencepiece", "huggingface_hub", "hf_xet", "tqdm", "more_itertools", "jinja2",
    "markupsafe", "protobuf", "torch",
    "regex", "requests", "urllib3", "idna", "certifi", "charset_normalizer", "filelock", "fsspec",
    "yaml", "pyyaml",
})
# File kinds that hold model weights. Not ``.npz``: numpy's own array format, which numpy
# ships as test data; the old engine's weights in that format sit under its own name.
MODEL_SUFFIXES = frozenset({".gguf", ".ggml", ".onnx", ".ort", ".safetensors", ".pt", ".pth", ".ckpt",
                            ".tflite", ".mlmodel", ".mlmodelc", ".mlpackage"})
# Where a frozen core's packages sit, and protobuf's namespace folder. PyInstaller puts
# the standard library's extension modules in LIB_DYNLOAD (under python3.N/) below it,
# also on the frozen core's import path.
IMPORT_ROOT = "_internal"
LIB_DYNLOAD = "lib-dynload"
NAMESPACES = {"google": "protobuf"}
# Loose module files Python imports from a folder: source, bytecode, extension modules.
MODULE_SUFFIXES = (".py", ".pyc", ".so")
JEV = "escuchito_core.jev"
# ZIP formats Python imports from; PyInstaller ships its stdlib modules as base_library.zip.
ZIP_SUFFIXES = frozenset({".zip", ".egg", ".whl"})
_DIST = re.compile(r"^(.+?)-[0-9][^/]*\.(dist|egg)-info$")
# Headers that tell a file's kind by its content (MOD-1): a GGUF model, and archives.
GGUF = b"GGUF"
ZIP_HEADS = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")
ARCHIVE_HEADS = (b"\x1f\x8b", b"BZh", b"\xfd7zXZ\x00", b"\x28\xb5\x2f\xfd", b"7z\xbc\xaf\x27\x1c")
TAR_MAGIC, TAR_AT = b"ustar", 257
HEAD_BYTES = TAR_AT + len(TAR_MAGIC)


def _norm(name: str) -> str:
    return re.sub(r"[-.]+", "_", name).lower()


def catalogue_models(path: Path = CATALOGUE) -> list[dict]:
    return json.loads(Path(path).read_text(encoding="utf-8"))["models"]


def model_files(models: Sequence[dict]) -> list[dict]:
    """Every file the catalogue describes: each entry's download and, for an archive, each
    file it extracts. ``named`` marks those also matched by name: the download and the
    model ``extract.use`` names. An archive's other members (its ``LICENSE``) are matched
    by size and sha256 only: their names are every licence folder's, the app's own too."""
    files = []
    for model in models:
        files.append({"id": model["id"], "name": model["file"], "size": model["size"],
                      "sha256": model["sha256"], "named": True})
        extract = model.get("extract") or {}
        for member in extract.get("files", []):
            name = member["member"].rsplit("/", 1)[-1]
            files.append({"id": model["id"], "name": name, "size": member["size"], "sha256": member["sha256"],
                          "named": name == extract.get("use")})
    return files


def _digest(read: Callable[[], BinaryIO]) -> str:
    with read() as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


class _Catalogue:
    """The catalogue's files by name and by size, and the MOD-1 check of one file."""

    def __init__(self, models: Sequence[dict]):
        files = model_files(models)
        self.names = {f["name"]: f for f in files if f["named"]}
        self.by_size: dict[int, list[dict]] = {}
        for f in files:
            self.by_size.setdefault(f["size"], []).append(f)

    def problem(self, where: str, name: str, size: Optional[int], read: Callable[[], BinaryIO]) -> Optional[str]:
        """Why the file ``name`` (``size`` bytes, ``None`` for a folder) is a model, if it is."""
        if Path(name).suffix.lower() in MODEL_SUFFIXES:
            return f"{where}: a model file (MOD-1)"
        if name in self.names:
            return f"{where}: the catalogue's file for {self.names[name]['id']} (MOD-1)"
        if size in self.by_size:
            digest = _digest(read)
            for f in self.by_size[size]:
                if digest == f["sha256"]:
                    return f"{where}: the catalogue model {f['id']} ({f['name']}) under another name (MOD-1)"
        return None


def _content_kind(head: bytes) -> Optional[str]:
    """``gguf``, ``zip`` or ``archive`` by a file's first bytes, or None."""
    if head.startswith(GGUF):
        return "gguf"
    if head.startswith(ZIP_HEADS):
        return "zip"
    if head.startswith(ARCHIVE_HEADS) or head[TAR_AT:HEAD_BYTES] == TAR_MAGIC:
        return "archive"
    return None


def _head(path: Path) -> bytes:
    with path.open("rb") as handle:
        return handle.read(HEAD_BYTES)


def _removed_package(entry: Path) -> bool:
    """A removed package's metadata, or its top-level folder: directly under the import
    root, or protobuf under ``google``. A folder deeper in another package that only
    shares a name (numpy's ``random/_examples/numba``) is not one."""
    match = _DIST.match(entry.name)
    if match:
        return _norm(match[1]) in REMOVED
    parent = entry.parent.name
    return ((parent == IMPORT_ROOT and _norm(entry.name) in REMOVED)
            or NAMESPACES.get(parent) == _norm(entry.name))


def _link_problem(entry: Path, rel: str, root: Path) -> Optional[str]:
    """Why a symbolic link is refused: it cannot be resolved (a loop), or it leads out of
    the checked tree, where nothing it reaches is checked. None for one that stays inside."""
    try:
        target = entry.resolve()
    except (OSError, RuntimeError) as exc:
        return f"{rel}: a link that cannot be resolved ({exc})"
    if not target.is_relative_to(root):
        return f"{rel}: a link out of the checked tree, to {os.readlink(entry)}"
    return None


def _walk(root: Path, resolved_root: Path) -> tuple[list[Path], set[Path]]:
    """Every entry under ``root``, sorted, each by the path an import would use: a folder
    link that stays inside the tree is walked under its own name, as a folder is (ADV-3).
    And the folder links to a folder that holds them (a cycle), which are not walked."""
    entries, cycles = [], set()
    pending = [(root, (resolved_root,))]  # a folder, by its path here, and the real folders above it
    while pending:
        folder, chain = pending.pop()
        for entry in folder.iterdir():
            entries.append(entry)
            if not entry.is_dir():  # a file, a link to one, or a link that cannot be followed
                continue
            try:
                real = entry.resolve(strict=True)
            except (OSError, RuntimeError):
                continue  # a loop, refused by ``_link_problem``
            if entry.is_symlink() and not real.is_relative_to(resolved_root):
                continue  # out of the tree, refused by ``_link_problem``
            if real in chain:
                cycles.add(entry)
            else:
                pending.append((entry, chain + (real,)))
    return sorted(entries), cycles


def problems(root: Path, *, models: Sequence[dict], modules: Iterable[str]) -> list[str]:
    """Every entry under ``root`` (``_walk``: through a folder link too, by its own name),
    every loose module file under an import root (``_loose_module``) and every archive
    module refused. A link that loops, leads out of ``root`` or makes a cycle is refused;
    one that stays inside is checked as what it leads to, under its own name. A file
    inside a folder already refused is not refused again as a module."""
    root = Path(root)
    found, refused = [], []
    catalogue = _Catalogue(models)
    resolved_root = root.resolve()
    entries, cycles = _walk(root, resolved_root)
    for entry in entries:
        rel = entry.relative_to(root).as_posix()
        if entry.is_symlink() and (problem := _link_problem(entry, rel, resolved_root)):
            found.append(problem)
            continue
        if entry in cycles:
            found.append(f"{rel}: a link to a folder that holds it, so the names through it never end")
            continue
        regular = entry.is_file()  # a link inside the tree: what it leads to
        kind = _content_kind(_head(entry)) if regular else None
        zipped = regular and (kind == "zip" or entry.suffix.lower() in ZIP_SUFFIXES)
        if OLD_ENGINE in entry.name.lower():
            found.append(f"{rel}: a name holding {OLD_ENGINE} (SAT-22)")
            refused.append(rel + "/")
        elif entry.is_dir() and _removed_package(entry):
            found.append(f"{rel}: a package REM-4 removes")
            refused.append(rel + "/")
        elif problem := catalogue.problem(rel, entry.name, entry.stat().st_size if regular else None,
                                          lambda: entry.open("rb")):
            found.append(problem)
        elif kind == "gguf":
            found.append(f"{rel}: a GGUF model by its content (MOD-1)")
        elif (kind or zipped) and IMPORT_ROOT not in rel.split("/")[:-1]:
            found.append(f"{rel}: an archive outside the frozen core's {IMPORT_ROOT} folder (MOD-1)")
        elif zipped:
            found.extend(_zip_problems(entry, rel, catalogue))
        elif (regular and not rel.startswith(tuple(refused)) and (module := _loose_module(rel))
              and (problem := _module_problem(module))):
            found.append(f"{rel} holds {problem}")
    found.extend(f"frozen archive: {problem}" for module in sorted(modules) if (problem := _module_problem(module)))
    return found


def _module_problem(module: str) -> Optional[str]:
    if module == JEV or module.startswith(JEV + "."):
        return f"{module} (SAT-19: absent in 1.0.0)"
    if (OLD_ENGINE in module.lower() or _norm(module.split(".")[0]) in REMOVED
            or module.split(".")[:2] == ["google", "protobuf"]):
        return f"{module}, of a package REM-4 removes"
    return None


def _loose_module(rel: str) -> Optional[str]:
    """The module a loose ``.py``, ``.pyc`` or extension file holds, named as an import
    from its import root names it (``_internal``, or a ``lib-dynload`` below it), or None
    for a file of another kind or outside an import root. A same-named module deeper in
    another package (numpy's ``random/_examples/numba``) is named under that package."""
    parts = rel.split("/")
    if not parts[-1].endswith(MODULE_SUFFIXES) or IMPORT_ROOT not in parts[:-1]:
        return None
    below = parts[parts.index(IMPORT_ROOT) + 1:]
    while LIB_DYNLOAD in below[:-1]:
        below = below[below.index(LIB_DYNLOAD) + 1:]
    return _member_module("/".join(below))


def _member_module(name: str) -> str:
    """The module a ZIP member holds, as an import names it: ``a/b/__init__.pyc`` is ``a.b``."""
    parts = name.split("/")
    stem = parts[-1].split(".", 1)[0]
    return ".".join(parts[:-1] + ([] if stem == "__init__" else [stem]))


def _zip_problems(path: Path, rel: str, catalogue: _Catalogue) -> list[str]:
    """Each member of a bundled ZIP, checked as a file of the tree and a module of the
    archive are; a ZIP (or a member) that cannot be read is a problem, never a pass."""
    found = []
    try:
        with zipfile.ZipFile(path) as archive:
            for info in archive.infolist():
                name = info.filename.rstrip("/")
                where, dist = f"{rel} holds {name}", _DIST.match(name.split("/", 1)[0])
                if OLD_ENGINE in name.lower():
                    found.append(f"{where}: a name holding {OLD_ENGINE} (SAT-22)")
                elif dist and _norm(dist[1]) in REMOVED:
                    found.append(f"{where}: a package REM-4 removes")
                elif problem := _module_problem(_member_module(name)):
                    found.append(f"{rel} holds {problem}")
                elif problem := catalogue.problem(where, name.rsplit("/", 1)[-1],
                                                  None if info.is_dir() else info.file_size,
                                                  lambda: archive.open(info)):
                    found.append(problem)
                elif not info.is_dir() and _member_head(archive, info) == GGUF:
                    found.append(f"{where}: a GGUF model by its content (MOD-1)")
    except (OSError, EOFError, RuntimeError, ValueError, zipfile.BadZipFile, zlib.error) as exc:
        found.append(f"{rel}: cannot read the ZIP ({exc})")
    return found


def _member_head(archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> bytes:
    with archive.open(info) as member:
        return member.read(len(GGUF))


def archive_modules(executable: Path) -> list[str]:
    """The module names in the frozen core's archive (PyInstaller's own reader)."""
    from PyInstaller.archive.readers import CArchiveReader  # noqa: PLC0415 - the build venv has it

    package = CArchiveReader(str(executable))
    pyz = [name for name in package.toc if name.endswith(".pyz")]
    if not pyz:
        raise ValueError(f"no Python archive in {executable}")
    return sorted(name for archive in pyz for name in package.open_embedded_archive(archive).toc)


def check(target: Path, *, models: Optional[Sequence[dict]] = None,
          archive: Callable[[Path], Iterable[str]] = archive_modules) -> list[str]:
    """Check an ``.app`` (its whole tree, and its bundled core's archive) or a core folder."""
    target = Path(target)
    core = target / "Contents" / "Resources" / "core" if target.suffix == ".app" else target
    try:
        modules = list(archive(core / CORE_EXE))
        unread = []
    except Exception as exc:  # noqa: BLE001 - any failure to read means "not checked"
        modules, unread = [], [f"{core / CORE_EXE}: cannot read the frozen archive ({exc})"]
    return unread + problems(target, models=catalogue_models() if models is None else models, modules=modules)


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__.strip().splitlines()[-1].strip(), file=sys.stderr)
        return 2
    found = check(Path(argv[0]))
    for line in found:
        print(line, file=sys.stderr)
    print(f"bundle_check: {len(found)} problem(s) in {argv[0]}")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
