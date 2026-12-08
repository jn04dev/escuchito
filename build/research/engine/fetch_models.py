#!/usr/bin/env python3
"""Download the test models, each into its own folder, and verify sha256 where the
publisher gives one. Prints one line per file. No model is executed here."""
import hashlib, json, os, pathlib, subprocess, sys, urllib.request

ROOT = pathlib.Path(os.environ["RESEARCH_PROBE_DIR"]) / "models"  # the probe's working folder (README.md)
HF = [
    ("handy-computer/whisper-large-v3-turbo-gguf", "whisper-large-v3-turbo-Q8_0.gguf"),
    ("handy-computer/diar_streaming_sortformer_4spk-v2.1-gguf", "diar_streaming_sortformer_4spk-v2.1-Q8_0.gguf"),
    ("handy-computer/lang-id-voxlingua107-ecapa-gguf", "lang-id-voxlingua107-ecapa-Q8_0.gguf"),
]
GH = "https://github.com/k2-fsa/sherpa-onnx/releases/download"
SHERPA = [
    ("speaker-segmentation-models", "sherpa-onnx-pyannote-segmentation-3-0.tar.bz2"),
    ("speaker-recongition-models", "wespeaker_en_voxceleb_CAM++_LM.onnx"),
    ("speaker-recongition-models", "nemo_en_titanet_large.onnx"),
    ("speaker-recongition-models", "3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx"),
    ("speaker-recongition-models", "checksum.txt"),
]

def sha256(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()

def get(url, dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size > 0:
        return
    r = subprocess.run(["/usr/bin/curl", "-sSL", "--fail", "--retry", "3", "-C", "-", "-o", str(dest) + ".part", url])
    if r.returncode != 0:
        raise SystemExit(f"download failed: {url} (curl exit {r.returncode})")
    pathlib.Path(str(dest) + ".part").rename(dest)

for repo, fn in HF:
    tree = json.load(urllib.request.urlopen(f"https://huggingface.co/api/models/{repo}/tree/main", timeout=60))
    meta = next(x for x in tree if x["path"] == fn)
    want, size = meta["lfs"]["oid"], meta["size"]
    dest = ROOT / fn.replace(".gguf", "") / fn
    get(f"https://huggingface.co/{repo}/resolve/main/{fn}", dest)
    got = sha256(dest)
    print(f"{fn}: {dest.stat().st_size} bytes (expected {size}); sha256 {'OK' if got == want else 'MISMATCH ' + got[:16] + ' != ' + want[:16]}", flush=True)
    if got != want:
        sys.exit(2)

for tag, fn in SHERPA:
    dest = ROOT / ("sherpa-" + fn.split(".")[0]) / fn
    get(f"{GH}/{tag}/{fn.replace('+', '%2B')}", dest)
    print(f"{fn}: {dest.stat().st_size} bytes; sha256 {sha256(dest)[:16]}", flush=True)

ck = (ROOT / "sherpa-checksum" / "checksum.txt").read_text(errors="replace")
for tag, fn in SHERPA:
    if fn.endswith(".onnx"):
        got = sha256(ROOT / ("sherpa-" + fn.split(".")[0]) / fn)
        line = next((l for l in ck.splitlines() if fn in l), "")
        print(f"checksum.txt for {fn}: {'OK' if got in line else ('no entry' if not line else 'MISMATCH')}", flush=True)
print("DONE", flush=True)
