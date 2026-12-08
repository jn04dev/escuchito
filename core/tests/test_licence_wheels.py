"""Licence notices taken from a wheel are held to that wheel (PKG-3; deferred L14 row 14).

Each such file's entry in ``index.json`` names the package and the file in its
``RECORD``; ``notices.wheel_problems`` compares the shipped file with the installed wheel's
``RECORD`` hash, so an edit of the notice together with its sha256 in the index (which
``notices.problems`` alone accepts) is refused, and ``build/package_core.py`` stops on it.
The ``RECORD`` hashes below were read from the pinned wheels themselves
(``transcribe_cpp_native-0.4.2``, ``sherpa_onnx-2.0.1``, and for row 2's components each
pinned wheel's ``RECORD`` as installed), not from the files under test.
"""
import base64
import hashlib
import json
import random
import unittest

from tests.test_licence_notices import LICENCES, ScratchCopy, notices
from tests.test_run_scratch_roots import SEEDS, _fresh_seed

RECORDS = {
    ("transcribe-cpp-native", "transcribe_cpp_native-0.4.2.dist-info/licenses/LICENSE"):
        "hqU2M7VvawKdPLQhWLzHqsDN_4mKzrE-g7k-Nou8SsY",
    ("transcribe-cpp-native", "transcribe_cpp_native-0.4.2.dist-info/licenses/ggml/LICENSE"):
        "lPKbvtaiLDW5ksXG6_DnyS8TuDa5Dzb0YcnPLw8dAQ0",
    ("transcribe-cpp-native", "transcribe_cpp_native-0.4.2.dist-info/licenses/src/third_party/silero_vad/LICENSE"):
        "LmPpo4tuj8DHvDfOF0ysoYYocIVsba9Wl8-3heklUgs",
    ("transcribe-cpp-native", "transcribe_cpp_native-0.4.2.dist-info/licenses/src/third_party/miniz/LICENSE"):
        "byD6dnKwDi6XXCkd9zfPInrd860y42_vP-D0FuRmTT0",
    ("sherpa-onnx", "sherpa_onnx-2.0.1.dist-info/licenses/LICENSE"): "z8d0m5b2O9McPEK1xHG_dWgUBT6EfBDz6wA0F7xSPTA",
    # Row 2's components, from the RECORD of each pinned wheel as installed.
    ("numpy", "numpy-2.4.6.dist-info/licenses/LICENSE.txt"): "ZJpYmrMQdueenOYrok6umVlZgSQXZkDbyV-HvRDzT88",
    ("numpy", "numpy-2.4.6.dist-info/licenses/numpy/_core/include/numpy/libdivide/LICENSE.txt"):
        "-8U59H0M-DvGE3gID7hz1cFGMBJsrL_nVANcOSbapew",
    ("numpy", "numpy-2.4.6.dist-info/licenses/numpy/_core/src/common/pythoncapi-compat/COPYING"):
        "Pywf-nY4OlWuCqwByXN81wBQ3_Y-HwJmlPvp1mJXPJg",
    ("numpy", "numpy-2.4.6.dist-info/licenses/numpy/_core/src/highway/LICENSE"):
        "40AnDU9kOEVpqR1UastbCU1pzkfwwBXbd6u3Tcb4Fa8",
    ("numpy", "numpy-2.4.6.dist-info/licenses/numpy/_core/src/multiarray/dragon4_LICENSE.txt"):
        "97FDCeX1TlAismRI7v1BmYitoq7AHTwRYthKDqjyHyw",
    ("numpy", "numpy-2.4.6.dist-info/licenses/numpy/_core/src/npysort/x86-simd-sort/LICENSE.md"):
        "IR59c31heaCPeR67CpmJfOfNJFdBDFQodtElV27f6RA",
    ("numpy", "numpy-2.4.6.dist-info/licenses/numpy/_core/src/umath/svml/LICENSE"):
        "wXARRntP5uIPv77aTfCeWMK8pUgKBj5Vc1pAAKN5qtk",
    ("numpy", "numpy-2.4.6.dist-info/licenses/numpy/fft/pocketfft/LICENSE.md"):
        "qFyhP9-QFgtkoGmCFYaME7dNg1rQpOK6RHE7jFBYoFY",
    ("numpy", "numpy-2.4.6.dist-info/licenses/numpy/linalg/lapack_lite/LICENSE.txt"):
        "oUzCXhDUCjqnBbfeL7dkplNdjumy204XJJAFhUV9_VU",
    ("numpy", "numpy-2.4.6.dist-info/licenses/numpy/ma/LICENSE"): "BfO4g1GYjs-tEKvpLAxQ5YdcZFLVAJoAhMwpFVH_zKY",
    ("numpy", "numpy-2.4.6.dist-info/licenses/numpy/random/LICENSE.md"):
        "EDFmtiuARDr7nrNIjgUuoGvgz_VmuQjxmeVh_eSa8Z8",
    ("numpy", "numpy-2.4.6.dist-info/licenses/numpy/random/src/distributions/LICENSE.md"):
        "Rpd4vo8z1U4byqsowoHMRykW0tJz-DXlW8SH0wUD-s4",
    ("numpy", "numpy-2.4.6.dist-info/licenses/numpy/random/src/mt19937/LICENSE.md"):
        "DhETN7JUlKdzEGaV8OeZ9kK4VnqqzKTxFqdKgXcXkVY",
    ("numpy", "numpy-2.4.6.dist-info/licenses/numpy/random/src/pcg64/LICENSE.md"):
        "59T0-yA1jzFCEKiSrhc1HgSZOBNkb2l-w4c4XKKjaRg",
    ("numpy", "numpy-2.4.6.dist-info/licenses/numpy/random/src/philox/LICENSE.md"):
        "b1gopXIj1Mx_jqUFomI-e5eLJCdSwVFeNV9GuizsGAA",
    ("numpy", "numpy-2.4.6.dist-info/licenses/numpy/random/src/sfc64/LICENSE.md"):
        "nUCYhGAYMZzWjiKO5iIDYXh_c7zL8AI3qF5PyWIbmY8",
    ("numpy", "numpy-2.4.6.dist-info/licenses/numpy/random/src/splitmix64/LICENSE.md"):
        "JosMoGdZ0x6jymjdNfIOh3kW6Sexwqg15FkqPENUsfk",
    ("bleak", "bleak-3.0.2.dist-info/licenses/LICENSE"): "xAKaK2Ozgkq2i-hB9BSt293iDLec2-Jy-oDAsqvmU3Q",
    ("pyobjc-framework-cocoa", "pyobjc_framework_cocoa-12.2.1.dist-info/licenses/LICENSE.txt"):
        "DKBLB5KNSHK52bsiGHygQm3Yv6sI8m6toJmacdyBqv8",
    ("sounddevice", "sounddevice-0.5.5.dist-info/licenses/LICENSE"): "tu6iG7r7r3ohd-SS8b5rXvxvTnCLGYB3PeUc2qUvghE",
    ("sounddevice", "_sounddevice_data/portaudio-binaries/README.md"): "s8sFNWa284w4vfSCLlP4-KKjd-BcUD_dacUuXRxsEEw",
    ("cffi", "cffi-2.1.0.dist-info/licenses/LICENSE"): "W6JN3FcGf5JJrdZEw6_EGl1tw34jQz73Wdld83Cwr2M",
    ("pycparser", "pycparser-3.0.dist-info/licenses/LICENSE"): "DIRjmTaep23de1xE_m0WSXQV_PAV9cu1CMJL-YuBxbE",
    ("pyinstaller", "pyinstaller-6.21.0.dist-info/licenses/COPYING.txt"):
        "3Pdf25WdseO0HA-FBQadLs54G17Gs9Ck0wl1z8ZYAkU",
}
WHEEL_SOURCED = {"transcribe-cpp/LICENSE", "transcribe-cpp/ggml-LICENSE", "transcribe-cpp/silero_vad-LICENSE",
                 "transcribe-cpp/miniz-LICENSE", "sherpa-onnx/LICENSE", "3dspeaker-campplus/LICENSE"}


def record_of(table):
    def lookup(package, file):
        if (package, file) not in table:
            raise LookupError(f"{package} has no {file} in its RECORD")
        return table[(package, file)]
    return lookup


def record_hash(data):
    return base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()


class ShippedWheelNoticesTest(unittest.TestCase):
    def test_every_notice_taken_from_a_wheel_names_its_wheel_file(self):
        index = json.loads((LICENCES / "index.json").read_text(encoding="utf-8"))
        named = {f["path"] for c in index["components"] for f in c["files"] if "wheel" in f}
        self.assertLessEqual(WHEEL_SOURCED, named)

    def test_the_shipped_files_equal_the_pinned_wheels_records(self):
        self.assertEqual(notices.wheel_problems(LICENCES, record_of=record_of(RECORDS)), [])


class WheelSweepTest(ScratchCopy):
    """A seeded sweep (pinned seeds and a fresh one, printed): wheel-sourced notices changed
    or not, with the index's sha256 updated or not, and ``RECORD`` entries missing or not.
    Oracle: one problem for each such file whose ``RECORD`` entry is missing or whose bytes
    hash to anything but it."""

    def test_a_generated_sweep_of_edits(self):
        named = [f for c in self.index()["components"] for f in c["files"] if "wheel" in f]
        originals = {f["path"]: (self.root / f["path"]).read_bytes() for f in named}
        original_index = self.index()
        for seed in (*SEEDS, _fresh_seed()):
            rng = random.Random(seed)
            for _ in range(25):
                table, shipped, index = dict(RECORDS), {}, json.loads(json.dumps(original_index))
                items = [f for c in index["components"] for f in c["files"] if "wheel" in f]
                for item in items:
                    data = originals[item["path"]]
                    if rng.random() < 0.2:
                        data = data + b"\n" if rng.random() < 0.5 else data.replace(b"Copyright", b"Copyleft", 1)
                    (self.root / item["path"]).write_bytes(data)
                    shipped[item["path"]] = data
                    if rng.random() < 0.5:
                        item["sha256"] = hashlib.sha256(data).hexdigest()
                    if rng.random() < 0.1:
                        table.pop((item["wheel"]["package"], item["wheel"]["file"]), None)
                keys = [(item["wheel"]["package"], item["wheel"]["file"]) for item in items]
                expected = sum(key not in table or record_hash(shipped[item["path"]]) != table[key]
                               for key, item in zip(keys, items))
                self.write_index(index)
                with self.subTest(seed=seed):
                    self.assertEqual(len(notices.wheel_problems(self.root, record_of=record_of(table))), expected)



class TwoFileEditTest(ScratchCopy):
    def test_a_notice_replaced_with_its_index_sha256_updated_is_refused_by_the_wheels_record(self):
        target = self.root / "sherpa-onnx" / "LICENSE"
        target.write_text("Proprietary. All rights reserved.\n")
        index = self.index()
        for component in index["components"]:
            for item in component["files"]:
                if item["path"] == "sherpa-onnx/LICENSE":
                    item["sha256"] = hashlib.sha256(target.read_bytes()).hexdigest()
        self.write_index(index)
        self.assertEqual(notices.problems(self.root), [])  # the index alone accepts it
        found = notices.wheel_problems(self.root, record_of=record_of(RECORDS))
        self.assertEqual(len(found), 1, found)
        self.assertIn("sherpa-onnx/LICENSE", found[0])

    def test_a_wheel_without_the_file_named_is_refused(self):
        named = [f for c in self.index()["components"] for f in c["files"] if "wheel" in f]
        found = notices.wheel_problems(self.root, record_of=record_of({}))
        self.assertEqual(len(found), len(named), found)


if __name__ == "__main__":
    unittest.main()
