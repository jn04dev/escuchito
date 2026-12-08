"""Which licence notices must come from a wheel is held outside ``index.json`` (TH-2, ADV-5).

``index.json`` is the Licences screen's file, and editing it must not switch off the check
that holds a notice to its wheel's ``RECORD`` (deferred L14 row 14). So the list of
notices that must come from a wheel, each with its package and ``RECORD`` file, is fixed
in ``build/notices.py``; ``notices.wheel_problems`` checks every one of them, and the
index must name the same wheel file. A notice replaced with its index sha256 updated is
refused whether its ``wheel`` field is kept, removed, renamed, made null or pointed at
another file, and so is any of those edits alone, or the entry moved to another path.

``BOUND`` below is written here from the wheels themselves (the paths each pinned wheel's
``RECORD`` lists, as ``test_licence_wheels.RECORDS`` holds their hashes): the six notices
of L14 and the 24 of row 2. Held by a seeded sweep of index edits against an oracle
written here (pinned seeds and a fresh one, printed).
"""
import hashlib
import json
import random
import unittest

from tests.test_licence_notices import LICENCES, ScratchCopy, notices
from tests.test_licence_wheels import RECORDS, record_of
from tests.test_run_scratch_roots import SEEDS, _fresh_seed

TCPP, SHERPA = "transcribe_cpp_native-0.4.2.dist-info/licenses/", "sherpa_onnx-2.0.1.dist-info/licenses/LICENSE"
NUMPY = "numpy-2.4.6.dist-info/licenses/"
BOUND = {
    "transcribe-cpp/LICENSE": ("transcribe-cpp-native", TCPP + "LICENSE"),
    "transcribe-cpp/ggml-LICENSE": ("transcribe-cpp-native", TCPP + "ggml/LICENSE"),
    "transcribe-cpp/silero_vad-LICENSE": ("transcribe-cpp-native", TCPP + "src/third_party/silero_vad/LICENSE"),
    "transcribe-cpp/miniz-LICENSE": ("transcribe-cpp-native", TCPP + "src/third_party/miniz/LICENSE"),
    "sherpa-onnx/LICENSE": ("sherpa-onnx", SHERPA),
    "3dspeaker-campplus/LICENSE": ("sherpa-onnx", SHERPA),
    "bleak/LICENSE": ("bleak", "bleak-3.0.2.dist-info/licenses/LICENSE"),
    "pyobjc/LICENSE.txt": ("pyobjc-framework-cocoa", "pyobjc_framework_cocoa-12.2.1.dist-info/licenses/LICENSE.txt"),
    "sounddevice/LICENSE": ("sounddevice", "sounddevice-0.5.5.dist-info/licenses/LICENSE"),
    "portaudio/README.md": ("sounddevice", "_sounddevice_data/portaudio-binaries/README.md"),
    "cffi/LICENSE": ("cffi", "cffi-2.1.0.dist-info/licenses/LICENSE"),
    "pycparser/LICENSE": ("pycparser", "pycparser-3.0.dist-info/licenses/LICENSE"),
    "pyinstaller/COPYING.txt": ("pyinstaller", "pyinstaller-6.21.0.dist-info/licenses/COPYING.txt"),
    **{f"numpy/{rel}": ("numpy", NUMPY + rel) for rel in (
        "LICENSE.txt", "numpy/_core/include/numpy/libdivide/LICENSE.txt",
        "numpy/_core/src/common/pythoncapi-compat/COPYING", "numpy/_core/src/highway/LICENSE",
        "numpy/_core/src/multiarray/dragon4_LICENSE.txt", "numpy/_core/src/npysort/x86-simd-sort/LICENSE.md",
        "numpy/_core/src/umath/svml/LICENSE", "numpy/fft/pocketfft/LICENSE.md",
        "numpy/linalg/lapack_lite/LICENSE.txt", "numpy/ma/LICENSE", "numpy/random/LICENSE.md",
        "numpy/random/src/distributions/LICENSE.md", "numpy/random/src/mt19937/LICENSE.md",
        "numpy/random/src/pcg64/LICENSE.md", "numpy/random/src/philox/LICENSE.md",
        "numpy/random/src/sfc64/LICENSE.md", "numpy/random/src/splitmix64/LICENSE.md")},
}


def entry(index, path):
    return next(f for c in index["components"] for f in c["files"] if f["path"] == path)


class BindingCase(ScratchCopy):
    def replace(self, index, path, text=b"Proprietary. All rights reserved.\n"):
        """The notice at ``path`` replaced, and its sha256 in ``index`` updated to match."""
        (self.root / path).write_bytes(text)
        entry(index, path)["sha256"] = hashlib.sha256(text).hexdigest()

    def found(self):
        return notices.wheel_problems(self.root, record_of=record_of(RECORDS))


class BoundOutsideTheIndexTest(BindingCase):
    def test_the_shipped_notices_pass(self):
        self.assertEqual(notices.wheel_problems(LICENCES, record_of=record_of(RECORDS)), [])

    def test_every_wheel_notice_replaced_with_its_wheel_field_removed_is_refused(self):
        """TH-2's and ADV-5's edit, on each of the 30: the notice replaced, its index sha256
        updated, its ``wheel`` field removed. The index check alone accepts it."""
        for path in BOUND:
            with self.subTest(path=path):
                self.setUp()
                index = self.index()
                self.replace(index, path)
                del entry(index, path)["wheel"]
                self.write_index(index)
                self.assertEqual(notices.problems(self.root), [])
                found = self.found()
                self.assertTrue(found and all(path in line for line in found), found)

    def test_a_missing_null_renamed_or_redirected_wheel_field_alone_is_refused(self):
        path, original = "bleak/LICENSE", self.index()
        for edit in ("removed", "null", "renamed", "other package", "other file", "extra key"):
            with self.subTest(edit=edit):
                index = json.loads(json.dumps(original))
                item = entry(index, path)
                if edit == "removed":
                    del item["wheel"]
                elif edit == "null":
                    item["wheel"] = None
                elif edit == "renamed":
                    item["wheels"] = item.pop("wheel")
                elif edit == "other package":
                    item["wheel"]["package"] = "cffi"
                elif edit == "other file":
                    item["wheel"]["file"] = "cffi-2.1.0.dist-info/licenses/LICENSE"
                else:
                    item["wheel"]["note"] = "x"
                self.write_index(index)
                found = self.found()
                self.assertEqual(len(found), 1, found)
                self.assertIn(path, found[0])

    def test_an_entry_moved_to_another_path_is_refused(self):
        """The index entry and its file moved to a new name: the bound name ships no more."""
        index = self.index()
        (self.root / "bleak/LICENSE").rename(self.root / "bleak/LICENCE")
        entry(index, "bleak/LICENSE")["path"] = "bleak/LICENCE"
        self.write_index(index)
        self.assertEqual(notices.problems(self.root), [])
        found = self.found()
        self.assertTrue(any("bleak/LICENSE:" in line for line in found), found)
        self.assertTrue(any("bleak/LICENCE:" in line for line in found), found)

    def test_a_wheel_named_for_a_notice_the_build_does_not_bind_is_refused(self):
        index = self.index()
        entry(index, "ffmpeg/COPYING.LGPLv2.1")["wheel"] = {"package": "cffi",
                                                           "file": "cffi-2.1.0.dist-info/licenses/LICENSE"}
        self.write_index(index)
        found = self.found()
        self.assertEqual(len(found), 1, found)
        self.assertIn("ffmpeg/COPYING.LGPLv2.1", found[0])


class IndexEditSweepTest(BindingCase):
    """Oracle: a problem names each bound notice whose index entries do not all name its
    wheel file exactly (or that no entry lists), or whose shipped bytes are not its
    ``RECORD`` hash; and each other entry that names a wheel. Nothing else."""

    EDITS = ("field removed", "field renamed", "field null", "package changed", "file redirected",
             "path redirected", "hash updated", "notice replaced", "notice replaced, hash updated")

    def test_a_generated_sweep_of_index_edits(self):
        original = self.index()
        texts = {path: (self.root / path).read_bytes() for path in BOUND}
        for seed in (*SEEDS, _fresh_seed()):
            rng = random.Random(seed)
            for _ in range(30):
                for path, data in texts.items():
                    (self.root / path).write_bytes(data)
                    (self.root / (path + ".moved")).unlink(missing_ok=True)
                index = json.loads(json.dumps(original))
                expected, edits = set(), []
                for path in rng.sample(sorted(BOUND), rng.randint(0, 4)):
                    edit = rng.choice(self.EDITS)
                    edits.append((path, edit))
                    item = entry(index, path)
                    if edit == "field removed":
                        del item["wheel"]
                    elif edit == "field renamed":
                        item[rng.choice(["Wheel", "wheels", "source"])] = item.pop("wheel")
                    elif edit == "field null":
                        item["wheel"] = None
                    elif edit == "package changed":
                        item["wheel"]["package"] = rng.choice(["numpy", "bleak", "Bleak", ""])
                    elif edit == "file redirected":
                        item["wheel"]["file"] = rng.choice(sorted({f for _, f in BOUND.values()}))
                    elif edit == "path redirected":
                        (self.root / path).rename(self.root / (path + ".moved"))
                        item["path"] = path + ".moved"
                        expected.add(path + ".moved")  # it names a wheel it is not bound to
                    elif edit == "hash updated":
                        item["sha256"] = "0" * 64
                        continue  # the index check's business; the wheel's RECORD still matches
                    else:
                        data = texts[path] + b"\n"
                        (self.root / path).write_bytes(data)
                        if edit.endswith("hash updated"):
                            item["sha256"] = hashlib.sha256(data).hexdigest()
                    if edit in ("file redirected", "package changed"):
                        if item["wheel"] == {"package": BOUND[path][0], "file": BOUND[path][1]}:
                            continue  # the same wheel file drawn again: no change
                    expected.add(path)
                self.write_index(index)
                found = self.found()
                named = {line.split(": ", 1)[0] for line in found}
                with self.subTest(seed=seed, edits=edits):
                    self.assertEqual(named, expected, found)


if __name__ == "__main__":
    unittest.main()
