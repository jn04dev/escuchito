"""The shipped model catalogue (MOD-2, PKG-3, NFR-5; plan card L06).

Expected values are written out from the publishers' own listings, read on 2026-11-20
(Hugging Face's tree API for the speech model, GitHub's release API and the release's
``checksum.txt`` for the speaker models; the diarization model, added on 2026-12-23,
from Hugging Face's), and from the licence notes the coordinator
passed in the lane brief. They are not read from the catalogue under test.
"""
import unittest

from escuchito_core.models import store

PARAKEET = "parakeet-ultra-Q8_0"
DIARIZATION = "Nemotron-3-Diarization-Q8_0"
SEGMENTATION = "sherpa-onnx-pyannote-segmentation-3-0"
VOICEPRINT = "3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced"
# Where huggingface.co may send a download: every hf.co host of the CDN and file storage in
# https://huggingface.co/.well-known/meta.json, read on 2026-12-23. On that day one download
# went to the first and the next to the second.
HF_DELIVERY = [
    "us.aws.cdn.hf.co",
    "us.gcp.cdn.hf.co",
    "aws.cdn.hf.co",
    "us-east-1.aws.cdn.hf.co",
    "us-west-2.aws.cdn.hf.co",
    "eu-west-3.aws.cdn.hf.co",
    "ap-southeast-1.aws.cdn.hf.co",
    "us-east1.us.gcp.cdn.hf.co",
    "us-central1.us.gcp.cdn.hf.co",
    "us-west4.us.gcp.cdn.hf.co",
    "europe-west4.us.gcp.cdn.hf.co",
    "asia-southeast1.us.gcp.cdn.hf.co",
    "cdn-lfs.hf.co",
    "cdn-lfs-us-1.hf.co",
    "cdn-lfs-eu-1.hf.co",
    "transfer.xethub.hf.co",
    "transfer.xethub-eu.hf.co",
]
# MOD-2: host and delivery hosts, repository or release, file name, size, sha256,
# licence, notice, whether it is an archive to extract.
NINE = ("host", "delivery_hosts", "repository", "file", "size", "sha256", "licence",
        "notice", "archive")


def by_id():
    return {e["id"]: e for e in store.catalogue()["models"]}


class ShippedCatalogueTests(unittest.TestCase):
    def test_lists_exactly_the_four_models_of_mod_2(self):
        self.assertEqual({i: e["file"] for i, e in by_id().items()}, {
            PARAKEET: "parakeet-ultra-Q8_0.gguf",
            DIARIZATION: "Nemotron-3-Diarization-Q8_0.gguf",
            SEGMENTATION: "sherpa-onnx-pyannote-segmentation-3-0.tar.bz2",
            VOICEPRINT: "3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx"})

    def test_every_entry_has_the_nine_fields_of_mod_2(self):
        for entry in store.catalogue()["models"]:
            with self.subTest(entry["id"]):
                self.assertEqual([f for f in NINE if f not in entry], [])
                self.assertTrue(all(isinstance(entry[f], str) and entry[f]
                                    for f in ("host", "repository", "file", "sha256", "licence", "notice")))
                self.assertTrue(entry["delivery_hosts"])
                self.assertTrue(all(isinstance(h, str) and h for h in entry["delivery_hosts"]))
                self.assertIs(type(entry["size"]), int)
                self.assertIs(type(entry["archive"]), bool)

    def test_sizes_and_sha256_are_the_publishers(self):
        self.assertEqual({i: (e["size"], e["sha256"]) for i, e in by_id().items()}, {
            PARAKEET: (740363168, "007a59761e9258779f189df396b50d12b83bb5b79e66df4b955c230d2f2a0a59"),
            DIARIZATION: (108664384, "8bb6dbb3de10c94f2b413e83e0219f6a7c4a86e3a9be3074e2b46e17b9770028"),
            SEGMENTATION: (6958444, "24615ee884c897d9d2ba09bb4d30da6bb1b15e685065962db5b02e76e4996488"),
            VOICEPRINT: (28281165, "53cab20ba8f2eb2f6e2d89ecc18e88ef3222169b61b4419cbc13666744a4574b")})

    def test_hosts_and_where_each_file_comes_from(self):
        entries = by_id()
        speech = entries[PARAKEET]
        self.assertEqual((speech["host"], speech["delivery_hosts"], speech["repository"], speech["revision"]),
                         ("huggingface.co", HF_DELIVERY, "handy-computer/parakeet-ultra-gguf",
                          "a1539be1b849ea7463b88343e5277b373d0c4ea9"))
        self.assertEqual(speech["url"], "https://huggingface.co/handy-computer/parakeet-ultra-gguf/resolve/"
                                        "a1539be1b849ea7463b88343e5277b373d0c4ea9/parakeet-ultra-Q8_0.gguf")
        labeller = entries[DIARIZATION]
        self.assertEqual((labeller["host"], labeller["delivery_hosts"], labeller["repository"], labeller["revision"]),
                         ("huggingface.co", HF_DELIVERY, "handy-computer/Nemotron-3-Diarization-gguf",
                          "dfb4385f5adcd8a108821404b787dbf3835b4590"))
        self.assertEqual(labeller["url"], "https://huggingface.co/handy-computer/Nemotron-3-Diarization-gguf/resolve/"
                                          "dfb4385f5adcd8a108821404b787dbf3835b4590/Nemotron-3-Diarization-Q8_0.gguf")
        for model_id, release in ((SEGMENTATION, "speaker-segmentation-models"),
                                  (VOICEPRINT, "speaker-recongition-models")):  # the publisher's spelling
            with self.subTest(model_id):
                entry = entries[model_id]
                self.assertEqual((entry["host"], entry["delivery_hosts"], entry["repository"], entry["release"]),
                                 ("github.com", ["release-assets.githubusercontent.com"], "k2-fsa/sherpa-onnx", release))
                self.assertEqual(entry["url"], f"https://github.com/k2-fsa/sherpa-onnx/releases/download/"
                                               f"{release}/{entry['file']}")

    def test_speech_model_id_is_its_entry_and_its_file_name_without_extension(self):
        # 6.2 and ENG-8: SPEECH_MODEL_ID is the speech entry's id and the file's stem.
        self.assertEqual(store.SPEECH_MODEL_ID, PARAKEET)
        speech = by_id()[store.SPEECH_MODEL_ID]
        self.assertEqual((speech["kind"], speech["file"]), ("speech", PARAKEET + ".gguf"))
        self.assertEqual((store.DIARIZATION_MODEL_ID, by_id()[DIARIZATION]["kind"]), (DIARIZATION, "diarization"))
        self.assertEqual((store.SEGMENTATION_MODEL_ID, store.VOICEPRINT_MODEL_ID), (SEGMENTATION, VOICEPRINT))
        self.assertEqual((by_id()[SEGMENTATION]["kind"], by_id()[VOICEPRINT]["kind"]), ("segmentation", "voiceprint"))

    def test_licences_and_the_notices_pkg_3_asks_for(self):
        entries = by_id()
        self.assertEqual({i: e["licence"] for i, e in entries.items()},
                         {PARAKEET: "CC-BY-4.0", DIARIZATION: "OpenMDW-1.1", SEGMENTATION: "MIT", VOICEPRINT: "Apache-2.0"})
        # PKG-3: Parakeet credits NVIDIA, Moondream and handy-computer and links CC BY 4.0
        # (the licence notes' recommended text, word for word).
        self.assertEqual(entries[PARAKEET]["notice"],
                         "Parakeet Ultra by Moondream, post-trained from NVIDIA parakeet-tdt-0.6b-v3; "
                         "GGUF conversion by handy-computer (see NOTICE). Licensed under CC BY 4.0, "
                         "https://creativecommons.org/licenses/by/4.0/ . Provided as is, without warranties.")
        # The notes: "Copyright (c) 2022 CNRS" with the MIT permission notice, and the credit.
        segmentation = entries[SEGMENTATION]["notice"]
        self.assertTrue(segmentation.startswith(
            "pyannote segmentation-3.0, ONNX conversion by k2-fsa/sherpa-onnx.\n\nMIT License\n\n"
            "Copyright (c) 2022 CNRS\n\nPermission is hereby granted, free of charge,"))
        self.assertIn("The above copyright notice and this permission notice shall be included in all\n"
                      "copies or substantial portions of the Software.", segmentation)
        # OpenMDW 1.1 asks that its whole text goes with the model.
        labeller = entries[DIARIZATION]["notice"]
        self.assertTrue(labeller.startswith("Nemotron-3-Diarization by NVIDIA; GGUF conversion by handy-computer."))
        self.assertIn("OpenMDW License Agreement, version 1.1 (OpenMDW-1.1)", labeller)
        self.assertIn('THE MODEL MATERIALS ARE PROVIDED', labeller)
        # PKG-3's credit for CAM++, word for word.
        self.assertIn("CAM++ (iic/speech_campplus_sv_zh_en_16k-common_advanced, 3D-Speaker / Alibaba DAMO "
                      "Academy), ONNX export by k2-fsa/sherpa-onnx", entries[VOICEPRINT]["notice"])
        self.assertIn("Apache License 2.0", entries[VOICEPRINT]["notice"])

    def test_titanet_and_the_wespeaker_model_are_not_listed(self):
        names = " ".join(f"{e['id']} {e['file']}" for e in store.catalogue()["models"]).lower()
        self.assertNotIn("titanet", names)
        self.assertNotIn("wespeaker", names)

    def test_the_archive_lists_its_files_and_uses_model_onnx_not_the_8_bit_file(self):
        entries = by_id()
        self.assertEqual([e["archive"] for e in (entries[PARAKEET], entries[SEGMENTATION], entries[VOICEPRINT])],
                         [False, True, False])
        extract = entries[SEGMENTATION]["extract"]
        self.assertEqual(extract["use"], "model.onnx")  # SPK-14: not model.int8.onnx
        self.assertEqual([(f["member"], f["size"], f["sha256"]) for f in extract["files"]], [
            ("sherpa-onnx-pyannote-segmentation-3-0/model.onnx", 5992913,
             "220ad67ca923bef2fa91f2390c786097bf305bceb5e261d4af67b38e938e1079"),
            ("sherpa-onnx-pyannote-segmentation-3-0/LICENSE", 1061,
             "14d7016ad68e7394d6e6b78d96cc2ae431c905287b89674cfdf021e79e62b8ba")])

    def test_only_the_speech_model_is_looked_for_in_the_shared_cache(self):
        # MOD-3 names the speech model; the speaker models come from GitHub, not the Hub.
        self.assertEqual({i: bool(e.get("shared_cache")) for i, e in by_id().items()},
                         {PARAKEET: True, DIARIZATION: False, SEGMENTATION: False, VOICEPRINT: False})

    def test_the_obsolete_list_is_the_two_repositories_0_2_10_downloaded(self):
        self.assertEqual(store.catalogue()["obsolete"], ["mlx-community/whisper-large-v3-turbo",
                                                         "mlx-community/Qwen3-4B-Instruct-2507-4bit"])


if __name__ == "__main__":
    unittest.main()
