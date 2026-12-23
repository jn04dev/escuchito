"""The licence notices the app ships (PKG-3), and their hash check (build/notices.py).

The notices live in ``shell/ui/third_party/licences/``, one folder per component, with an
``index.json`` that the Licences screen reads and that records each file's sha256.
``build/package_core.py`` refuses to freeze the core when ``notices.problems`` reports
anything. ONNX Runtime's two files are also pinned to the sha256 values the ortnotice
lane read from Microsoft's own package (plan L14 card): an edit that updates the index
along with the file is still refused.
"""
import hashlib
import importlib.util
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
LICENCES = REPO / "shell" / "ui" / "third_party" / "licences"
CATALOGUE = REPO / "core" / "escuchito_core" / "models" / "catalog.json"


def _load():
    spec = importlib.util.spec_from_file_location("notices", REPO / "build" / "notices.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["notices"] = module
    spec.loader.exec_module(module)
    return module


notices = _load()

# From the card (plan section 9, L14), not from the code under test.
ORT_LICENSE_SHA256 = "2f07c72751aed99790b8a4869cf2311df85a860b22ded05fa22803587a48922c"
ORT_NOTICES_SHA256 = "0e07b95f3a8d6230037707c5c4a2b554d12c4cb67369669ac255635528ffcee2"
CAMPP_CREDIT = ("CAM++ (iic/speech_campplus_sv_zh_en_16k-common_advanced, 3D-Speaker / Alibaba DAMO "
                "Academy), ONNX export by k2-fsa/sherpa-onnx")


class ScratchCopy(unittest.TestCase):
    """Each test that changes a notice works on its own copy of the folder."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "licences"
        shutil.copytree(LICENCES, self.root)

    def index(self):
        return json.loads((self.root / "index.json").read_text(encoding="utf-8"))

    def write_index(self, data):
        (self.root / "index.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


class ShippedNoticesTest(unittest.TestCase):
    def test_the_shipped_notices_pass_their_hash_check(self):
        self.assertEqual(notices.problems(LICENCES), [])

    def test_onnx_runtime_ships_its_own_two_files_word_for_word(self):
        ort = LICENCES / "onnxruntime"
        self.assertEqual(hashlib.sha256((ort / "LICENSE").read_bytes()).hexdigest(), ORT_LICENSE_SHA256)
        data = (ort / "ThirdPartyNotices.txt").read_bytes()
        self.assertEqual(hashlib.sha256(data).hexdigest(), ORT_NOTICES_SHA256)
        self.assertEqual((len(data), data.count(b"\n")), (325054, 6121))

    def test_every_component_pkg3_names_is_listed(self):
        components = {c["id"]: c for c in json.loads((LICENCES / "index.json").read_text())["components"]}
        self.assertLessEqual({"transcribe-cpp", "sherpa-onnx", "onnxruntime", "parakeet-ultra",
                              "pyannote-segmentation-3-0", "3dspeaker-campplus",
                              "nemotron-3-diarization"}, set(components))
        self.assertIn("k2-fsa", components["onnxruntime"]["heading"])
        for who in ("NVIDIA", "Moondream", "handy-computer"):
            self.assertIn(who, components["parakeet-ultra"]["heading"])
        native = (LICENCES / "transcribe-cpp").iterdir()
        self.assertEqual(sorted(p.name for p in native),
                         ["LICENSE", "ggml-LICENSE", "miniz-LICENSE", "silero_vad-LICENSE"])
        campp = (LICENCES / "3dspeaker-campplus")
        self.assertIn(CAMPP_CREDIT, (campp / "NOTICE.txt").read_text(encoding="utf-8"))
        self.assertIn("Apache License\n                           Version 2.0, January 2004",
                      (campp / "LICENSE").read_text(encoding="utf-8"))

    def test_a_model_notice_says_what_its_download_says(self):
        """The Licences screen and the download (MOD-2's notice field) show the same text."""
        catalogue = {m["id"]: m for m in json.loads(CATALOGUE.read_text(encoding="utf-8"))["models"]}
        models = [c for c in json.loads((LICENCES / "index.json").read_text())["components"]
                  if c["kind"] == "model"]
        self.assertEqual(len(models), 4)
        for component in models:
            with self.subTest(component["id"]):
                self.assertFalse(component["bundled"])  # MOD-1: no model is in the app
                notice = (LICENCES / component["id"] / "NOTICE.txt").read_text(encoding="utf-8")
                self.assertEqual(notice.rstrip("\n"), catalogue[component["catalogue_id"]]["notice"].rstrip("\n"))


class HashCheckTest(ScratchCopy):
    def test_one_changed_byte_in_a_notice_is_refused(self):
        target = self.root / "transcribe-cpp" / "ggml-LICENSE"
        data = bytearray(target.read_bytes())
        data[0] ^= 1
        target.write_bytes(bytes(data))
        found = notices.problems(self.root)
        self.assertEqual(len(found), 1, found)
        self.assertIn("transcribe-cpp/ggml-LICENSE", found[0])

    def test_onnx_runtime_text_stays_pinned_even_with_the_index_updated(self):
        target = self.root / "onnxruntime" / "ThirdPartyNotices.txt"
        target.write_bytes(target.read_bytes() + b"\n")
        index = self.index()
        for component in index["components"]:
            for item in component["files"]:
                if item["path"] == "onnxruntime/ThirdPartyNotices.txt":
                    item["sha256"] = hashlib.sha256(target.read_bytes()).hexdigest()
        self.write_index(index)
        found = notices.problems(self.root)
        self.assertTrue(any("onnxruntime/ThirdPartyNotices.txt" in p and ORT_NOTICES_SHA256 in p for p in found), found)

    def test_a_missing_notice_is_refused(self):
        (self.root / "sherpa-onnx" / "LICENSE").unlink()
        found = notices.problems(self.root)
        self.assertTrue(any("sherpa-onnx/LICENSE" in p and "missing" in p for p in found), found)

    def test_a_file_the_index_does_not_list_is_refused(self):
        (self.root / "sherpa-onnx" / "EXTRA.txt").write_text("not in the index\n")
        found = notices.problems(self.root)
        self.assertTrue(any("sherpa-onnx/EXTRA.txt" in p for p in found), found)

    def test_a_path_outside_the_folder_is_refused(self):
        index = self.index()
        index["components"][0]["files"].append({"path": "../index.json", "sha256": "0" * 64})
        self.write_index(index)
        found = notices.problems(self.root)
        self.assertTrue(any("../index.json" in p for p in found), found)

    def test_an_unreadable_index_is_refused(self):
        (self.root / "index.json").write_text("{", encoding="utf-8")
        found = notices.problems(self.root)
        self.assertEqual(len(found), 1)
        self.assertIn("index.json", found[0])


if __name__ == "__main__":
    unittest.main()
