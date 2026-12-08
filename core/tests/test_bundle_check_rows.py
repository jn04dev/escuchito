"""build/bundle_check.py: what else must not ship (REM-4, MOD-1).

REM-4 removes the old engine's packages "and any package only they needed": besides
T0-3's names, the ones only the removed packages pulled in (regex, requests with urllib3,
idna, certifi and charset_normalizer, filelock, fsspec, yaml) are refused as a folder, as
metadata, as a module of the frozen archive and inside a bundled ZIP (deferred L14 row 5).
Each rule is held by a seeded sweep of generated trees against an oracle written here,
from the spec and the deferred row, not from the code (pinned seeds and a fresh one,
printed).

A model is also refused by its content: a file that starts as GGUF does (the speech
model's format) under any name, a ZIP under any name has its members checked, and an
archive of any kind (ZIP, gzip, bzip2, xz, zstd, 7z, tar) outside the frozen core's Python
folder (``_internal``, where the vendored ffmpeg sits too) is refused, since a re-packed
model would hide in one (row 4). Inside ``_internal``, numpy's own ``.npz`` files are ZIPs.

A symbolic link that leads out of the checked tree, or that cannot be resolved, is
refused; one that stays inside is checked as what it leads to, under its own name: a
removed package's folder, a loose module of one, a model's bytes (row 18).
"""
import io
import os
import random
import re
import shutil
import unittest
import zipfile

from tests.test_bundle_check import FrozenTree
from tests.test_run_scratch_roots import SEEDS, _fresh_seed

# REM-4's list, T0-3's "only they needed" and deferred row 5's, by import name and by
# distribution name where the two differ.
REMOVED_IMPORTS = {"numba", "llvmlite", "scipy", "tiktoken", "transformers", "tokenizers", "safetensors",
                   "sentencepiece", "huggingface_hub", "hf_xet", "tqdm", "more_itertools", "jinja2", "markupsafe",
                   "torch", "regex", "requests", "urllib3", "idna", "certifi", "charset_normalizer", "filelock",
                   "fsspec", "yaml"}
REMOVED_DISTS = (REMOVED_IMPORTS - {"yaml"}) | {"pyyaml", "protobuf"}
SHIPPED = ["numpy", "sherpa_onnx", "transcribe_cpp", "bleak", "cffi", "pycparser", "objc", "sounddevice",
           "requests_toolbelt", "yaml_tools", "certifi_extra", "idna2", "_regex_compat"]


def _norm(name):
    return re.sub(r"[-_.]+", "_", name).lower()


def _spell(rng, name):
    """A distribution name as a metadata folder may spell it: any case, ``-`` or ``_``."""
    name = re.sub(r"_", lambda _m: rng.choice(["_", "-"]), name)
    return "".join(c.upper() if rng.random() < 0.3 else c for c in name)


class RemovedPackagesSweepTest(FrozenTree):
    def test_a_generated_sweep_of_package_names_and_forms(self):
        for seed in (*SEEDS, _fresh_seed()):
            rng = random.Random(seed)
            for _ in range(80):
                form = rng.choice(["folder", "metadata", "archive", "zip"])
                pool = sorted(REMOVED_DISTS if form in ("metadata", "zip") else REMOVED_IMPORTS)
                name = rng.choice(pool + SHIPPED)
                expected = _norm(name) in (REMOVED_DISTS if form in ("metadata", "zip") else REMOVED_IMPORTS)
                modules = list(self.clean_modules)
                made = None
                if form == "folder":
                    made = self.put(f"_internal/{name}/__init__.py", b"code").parent
                elif form == "metadata":
                    made = self.put(f"_internal/{_spell(rng, name)}-1.2.3.dist-info/METADATA", b"meta").parent
                elif form == "archive":
                    modules.append(f"{name}.core")
                else:
                    self.zip("_internal/extra.zip", f"{_spell(rng, name)}-1.0.dist-info/METADATA")
                    made = self.core / "_internal" / "extra.zip"
                with self.subTest(seed=seed, form=form, name=name):
                    self.assertEqual(bool(self.problems(modules)), expected, self.problems(modules))
                if made is not None:
                    shutil.rmtree(made) if made.is_dir() else made.unlink()

    @property
    def clean_modules(self):
        from tests.test_bundle_check import CLEAN_MODULES
        return CLEAN_MODULES


ARCHIVE_HEADS = {"gzip": b"\x1f\x8b\x08\x00", "bzip2": b"BZh91AY&SY", "xz": b"\xfd7zXZ\x00\x00",
                 "zstd": b"\x28\xb5\x2f\xfd", "7z": b"7z\xbc\xaf\x27\x1c\x00\x04",
                 "tar": b"member.txt".ljust(257, b"\0") + b"ustar\x0000"}


def _zip_bytes(members):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for name, data in members:
            archive.writestr(name, data)
    return out.getvalue()


class ContentSweepTest(FrozenTree):
    def test_a_gguf_file_under_another_name_is_refused(self):
        self.put("_internal/sherpa_onnx/lib/blob.bin", b"GGUF\x03\x00\x00\x00 stand-in weights")
        self.assertOneProblem("blob.bin", "GGUF")

    def test_a_generated_sweep_of_file_contents_and_places(self):
        places = ["_internal/blob.dat", "_internal/numpy/lib/tests/data/x.npz", "_internal/bin/payload",
                  "licenses/extra.dat", "payload", "_internal_not/blob.dat"]
        for seed in (*SEEDS, _fresh_seed()):
            rng = random.Random(seed)
            for _ in range(80):
                rel, kind = rng.choice(places), rng.choice(["gguf", "zip", "zip", "archive", "plain", "near"])
                inside = rel.split("/")[0] == "_internal"
                if kind == "gguf":
                    data, expected = b"GGUF" + bytes(rng.randrange(256) for _ in range(28)), True
                elif kind == "zip":
                    member = rng.choice([("arr_0.npy", b"\x93NUMPY"), ("w.onnx", b"onnx"), ("m.bin", b"GGUF...."),
                                         ("notes.txt", b"text")])
                    data = _zip_bytes([("other.txt", b"x"), member])
                    expected = not inside or member[0] == "w.onnx" or member[1].startswith(b"GGUF")
                elif kind == "archive":
                    data, expected = ARCHIVE_HEADS[rng.choice(sorted(ARCHIVE_HEADS))] + b"payload", not inside
                elif kind == "near":
                    data, expected = rng.choice([b"GGU", b"GGUG", b"PK\x03", b"\x1f", b"BZ", b"7z"]) + b"x" * 300, False
                else:
                    data, expected = bytes(rng.randrange(1, 256) for _ in range(rng.randint(0, 600))), False
                    if data[:4] == b"GGUF" or data[:2] in (b"PK", b"\x1f\x8b"):
                        continue  # random bytes that happen to carry a header are another case
                path = self.put(rel, data)
                with self.subTest(seed=seed, rel=rel, kind=kind):
                    self.assertEqual(bool(self.problems()), expected, self.problems())
                path.unlink()


class LinkSweepTest(FrozenTree):
    def test_a_link_to_an_outside_folder_of_a_removed_package_is_refused(self):
        outside = self.core.parent / "outside" / "scipy"
        outside.mkdir(parents=True)
        (outside / "__init__.py").write_text("")
        (self.core / "_internal" / "scipy").symlink_to(outside)
        self.assertTrue(self.problems(), "a link out of the tree passed")

    def test_a_generated_sweep_of_links(self):
        """Oracle: refused when the link loops or leads out of the tree (to a model's bytes
        or anything else); inside, when its own name under ``_internal`` is a removed
        package's and it leads to a folder, or a removed package's loose module and it
        leads to a file. (A model's bytes inside the tree are refused where they lie.)"""
        data, outside = self.core / "_internal" / "data", self.core.parent / "outside"
        for folder in (data, outside):
            (folder / "pkg").mkdir(parents=True, exist_ok=True)
            (folder / "benign-file").write_bytes(b"code")
        (outside / "model-bytes").write_bytes(b"model bytes")
        (outside / "gguf").write_bytes(b"GGUF stand-in weights")
        names = ["lib.dylib", "blob.dat", "scipy", "scipy.cpython-312-darwin.so", "numpy-extra"]
        for seed in (*SEEDS, _fresh_seed()):
            rng = random.Random(seed)
            for _ in range(80):
                name = rng.choice(names)
                where = rng.choice(["inside", "inside", "outside", "dangling", "loop", "absolute inside"])
                what = rng.choice(["benign file", "folder"] + (["model bytes", "gguf"] if where == "outside" else []))
                link = self.core / "_internal" / name
                folder = outside if where == "outside" else data
                target = folder / ("pkg" if what == "folder" else what.replace(" ", "-"))
                if where == "dangling":
                    target = data / "missing"
                if where == "loop":
                    target = link
                link.symlink_to(target if where == "absolute inside" else os.path.relpath(target, link.parent))
                is_folder = what == "folder" and where not in ("dangling", "loop")
                expected = (where in ("outside", "loop")
                            or (where != "dangling" and ((name == "scipy" and is_folder)
                                                         or (name == "scipy.cpython-312-darwin.so" and not is_folder))))
                with self.subTest(seed=seed, name=name, where=where, what=what):
                    self.assertEqual(bool(self.problems()), expected, self.problems())
                link.unlink()

if __name__ == "__main__":
    unittest.main()
