"""Shared pieces for the speaker-labelling test (escuchito #17).

Audio reading, the recordings table, reference loading, voiceprint helpers and the
100 ms grid scoring. Holds no names, titles or transcript text: people are roles
(owner, speaker-1, speaker-2, speaker-3, meeting-N) and reference labels stay as the
reference wrote them (SPEAKER_00 ...).
"""
import json
import os
import wave
from itertools import permutations

import numpy as np

SAMPLE_RATE = 16000
GRID_S = 0.1
# Local inputs come from the environment (README.md); neither is committed. The field folder
# is needed only where a field recording is opened: unset, its paths name the variable.
PROBE = os.environ["RESEARCH_PROBE_DIR"]  # the probe's working folder
VALID = os.environ.get("RESEARCH_FIELD_DIR") or "$RESEARCH_FIELD_DIR"  # field recordings, references
RESULTS = os.path.join(PROBE, "results/speaker")
ENGINE_RAW = os.path.join(PROBE, "results/engine/raw")

RECORDINGS = {
    "pilot": {"audio": f"{PROBE}/pilot/B-580-880.wav", "device": "pendant",
              "ref": ("wx", f"{VALID}/wx2-B/session-B.json", 580.0, 880.0)},
    "field-A": {"audio": f"{VALID}/session-A/session-A.wav", "device": "pendant",
                "ref": ("wx", f"{VALID}/wx2-A/session-A.json", None, None)},
    "field-B": {"audio": f"{VALID}/session-B/session-B.wav", "device": "pendant",
                "ref": ("wx", f"{VALID}/wx2-B/session-B.json", None, None)},
    "meeting-1": {"audio": None, "device": "meeting",
                  "ref": ("vtt", f"{RESULTS}/ref/meeting-1.json", None, None)},
    "memo-1": {"audio": None, "device": "phone", "ref": None},
    "synth-1": {"audio": f"{RESULTS}/synth/synth-1.wav", "device": "mixed",
                "ref": ("synth", f"{RESULTS}/synth/synth-1.json", None, None)},
}
# The format the app keeps: HE-AAC mono 32 kbps .m4a, decoded back to 16 kHz WAV for the tools.
for _label in ("pilot", "field-B", "memo-1"):
    _kept = f"{RESULTS}/round2/kept/{_label}.16k.wav"  # round 2 remade them (byte-identical)
    RECORDINGS[f"{_label}-kept"] = dict(RECORDINGS[_label], format="kept",
                                        audio=_kept if os.path.exists(_kept) else f"{RESULTS}/kept/{_label}.16k.wav")

# The meeting and memo file names carry titles and names, so their paths live in a local,
# uncommitted file: results/speaker/paths.json, {"meeting-1": "/path.wav", "memo-1": "/path.wav"}.
_PATHS = os.path.join(RESULTS, "paths.json")
if os.path.exists(_PATHS):
    with open(_PATHS) as _f:
        for _label, _path in json.load(_f).items():
            RECORDINGS[_label]["audio"] = _path

MODELS = f"{PROBE}/models"
SORTFORMER = f"{MODELS}/diar_streaming_sortformer_4spk-v2.1-Q8_0/diar_streaming_sortformer_4spk-v2.1-Q8_0.gguf"
SEGMENTATION = f"{MODELS}/sherpa-sherpa-onnx-pyannote-segmentation-3-0/sherpa-onnx-pyannote-segmentation-3-0/model.onnx"
EMBEDDERS = {
    "wes": f"{MODELS}/sherpa-wespeaker_en_voxceleb_CAM++_LM/wespeaker_en_voxceleb_CAM++_LM.onnx",
    "tit": f"{MODELS}/sherpa-nemo_en_titanet_large/nemo_en_titanet_large.onnx",
    "3ds": f"{MODELS}/sherpa-3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced/"
           "3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx",
}


# ---------------------------------------------------------------- audio

def wav_frames(path):
    with wave.open(path, "rb") as w:
        if (w.getframerate(), w.getnchannels(), w.getsampwidth()) != (SAMPLE_RATE, 1, 2):
            raise SystemExit(f"{path}: need 16 kHz mono PCM16")
        return w.getnframes()


def read_wav(path, start=0, count=None):
    """float32 samples in [-1, 1] from sample `start`, `count` samples (None = to the end)."""
    with wave.open(path, "rb") as w:
        total = w.getnframes()
        w.setpos(start)
        raw = w.readframes(total - start if count is None else count)
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0


# ---------------------------------------------------------------- turns

def solo_spans(turns, min_s=0.0):
    """Per speaker, the parts of its turns that no other speaker's turn overlaps.

    turns: list of [start_s, end_s, speaker]. Returns {speaker: [[s, e], ...]} sorted.
    """
    edges = sorted({t[0] for t in turns} | {t[1] for t in turns})
    out = {}
    if not edges:
        return out
    starts = np.array([t[0] for t in turns])
    ends = np.array([t[1] for t in turns])
    spk = [t[2] for t in turns]
    for a, b in zip(edges, edges[1:]):
        if b - a <= 0:
            continue
        mid = (a + b) / 2
        active = {spk[i] for i in np.nonzero((starts <= mid) & (ends > mid))[0]}
        if len(active) == 1:
            s = active.pop()
            spans = out.setdefault(s, [])
            if spans and abs(spans[-1][1] - a) < 1e-6:
                spans[-1][1] = b
            else:
                spans.append([a, b])
    return {s: [x for x in v if x[1] - x[0] >= min_s] for s, v in out.items()}


def merge_spans(spans, gap=0.0):
    out = []
    for s, e in sorted(spans):
        if out and s - out[-1][1] <= gap:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return out


# ---------------------------------------------------------------- voiceprints

class Embedder:
    """A sherpa-onnx speaker embedding extractor with a plain `vec(samples)` call."""

    def __init__(self, model_path, threads=4):
        import sherpa_onnx
        cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=model_path, num_threads=threads)
        if not cfg.validate():
            raise SystemExit(f"bad embedding config: {model_path}")
        self.x = sherpa_onnx.SpeakerEmbeddingExtractor(cfg)

    def vec(self, samples):
        st = self.x.create_stream()
        st.accept_waveform(SAMPLE_RATE, samples)
        st.input_finished()
        v = np.array(self.x.compute(st), dtype=np.float32)
        return v / (np.linalg.norm(v) + 1e-12)


def gather(pcm, spans, offset_s, max_s):
    """Concatenate audio of spans (file seconds) from `pcm` that starts at offset_s,
    longest spans first, up to max_s seconds. Returns (samples, seconds used)."""
    parts, used = [], 0.0
    for s, e in sorted(spans, key=lambda x: x[0] - x[1]):
        take = min(e - s, max_s - used)
        if take <= 0:
            break
        a = int((s - offset_s) * SAMPLE_RATE)
        parts.append(pcm[a:a + int(take * SAMPLE_RATE)])
        used += take
    return (np.concatenate(parts) if parts else np.zeros(0, np.float32)), used


# ---------------------------------------------------------------- references

def load_reference(label):
    """Reference speech as word spans: list of [start_s, end_s, speaker] in the
    recording's own time. None if the recording has no reference (or it did not read)."""
    ref = RECORDINGS[label]["ref"]
    if ref is None:
        return None
    kind, path, t0, t1 = ref
    if not os.path.exists(path):
        return None
    with open(path) as f:
        d = json.load(f)
    spans = []
    if kind == "wx":
        for seg in d["segments"]:
            for w in seg.get("words", []):
                if "start" in w and "end" in w and "speaker" in w and w["end"] > w["start"]:
                    spans.append([w["start"], w["end"], w["speaker"]])
        if t0 is not None:
            spans = [[max(s, t0) - t0, min(e, t1) - t0, k] for s, e, k in spans if e > t0 and s < t1]
    elif kind == "synth":  # built recording: the truth turns, labelled by person
        spans = [list(t) for t in d["turns"]]
    else:  # vtt cues mapped to roles; cue spans stand in for word spans
        spans = [[c["start"], c["end"], c["speaker"]] for c in d["segments"] if c["n_words"] > 0]
    return spans


def load_turns(path):
    with open(path) as f:
        d = json.load(f)
    return d, d["turns"]


# ---------------------------------------------------------------- grid scoring

def to_grid(turns, n):
    """{speaker: bool array of n frames} from [start, end, speaker] turns."""
    g = {}
    for s, e, k in turns:
        a, b = int(round(s / GRID_S)), int(round(e / GRID_S))
        a, b = max(a, 0), min(b, n)
        if b > a:
            g.setdefault(k, np.zeros(n, bool))[a:b] = True
    return g


def assign(cost):
    """Minimum-cost one-to-one assignment (Hungarian method, rectangular allowed).
    Returns [(row, col), ...] for min(rows, cols) pairs."""
    cost = np.asarray(cost, float)
    flip = cost.shape[0] > cost.shape[1]
    a = cost.T if flip else cost
    n, m = a.shape
    if n == 0:
        return []
    INF = float("inf")
    u, v = [0.0] * (n + 1), [0.0] * (m + 1)
    p, way = [0] * (m + 1), [0] * (m + 1)
    for i in range(1, n + 1):
        p[0], j0 = i, 0
        minv, used = [INF] * (m + 1), [False] * (m + 1)
        while True:
            used[j0] = True
            i0, delta, j1 = p[j0], INF, 0
            for j in range(1, m + 1):
                if not used[j]:
                    cur = a[i0 - 1][j - 1] - u[i0] - v[j]
                    if cur < minv[j]:
                        minv[j], way[j] = cur, j0
                    if minv[j] < delta:
                        delta, j1 = minv[j], j
            for j in range(m + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while j0:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
    pairs = [(p[j] - 1, j - 1) for j in range(1, m + 1) if p[j]]
    return sorted((c, r) for r, c in pairs) if flip else sorted(pairs)


def _check_assign():
    """Brute-force cross-check of assign() on random small matrices."""
    rng = np.random.default_rng(0)
    for _ in range(200):
        r, c = (int(x) for x in rng.integers(1, 6, 2))
        m = rng.random((r, c))
        got = sum(m[i, j] for i, j in assign(m))
        if r <= c:
            best = min(sum(m[i, p[i]] for i in range(r)) for p in permutations(range(c), r))
        else:
            best = min(sum(m[p[j], j] for j in range(c)) for p in permutations(range(r), c))
        assert abs(got - best) < 1e-9, (m, got, best)
    return True


def compare(ref_turns, hyp_turns, n):
    """Score hypothesis turns against reference turns on the 100 ms grid.

    Returns a dict of the figures named in the brief. Confusion counts a reference
    speech frame the hypothesis labelled as wrong when none of the hypothesis
    speakers active there maps to a reference speaker active there.
    """
    R, H = to_grid(ref_turns, n), to_grid(hyp_turns, n)
    rk, hk = sorted(R), sorted(H)
    ov = np.array([[np.sum(R[a] & H[b]) for b in hk] for a in rk]) if rk and hk else np.zeros((len(rk), len(hk)))
    pairs = assign(-ov) if rk and hk else []
    mapping = {hk[j]: rk[i] for i, j in pairs}
    ref_any = np.zeros(n, bool)
    for a in rk:
        ref_any |= R[a]
    hyp_any = np.zeros(n, bool)
    for b in hk:
        hyp_any |= H[b]
    labelled = ref_any & hyp_any
    correct = np.zeros(n, bool)
    for b, a in mapping.items():
        correct |= H[b] & R[a]
    confused = labelled & ~correct
    min_ = GRID_S / 60
    per_hyp, per_ref = {}, {}
    for j, b in enumerate(hk):
        tot = int(np.sum(H[b] & ref_any))
        per_hyp[b] = {"min": round(np.sum(H[b]) * min_, 2), "mapped_to": mapping.get(b),
                      "purity": round(ov[:, j].max() / tot, 3) if tot else None,
                      "majority_ref": rk[int(np.argmax(ov[:, j]))] if tot else None}
    for i, a in enumerate(rk):
        tot = int(np.sum(R[a]))
        per_ref[a] = {"min": round(tot * min_, 2),
                      "coverage": round(ov[i].max() / tot, 3) if tot and len(hk) else 0.0,
                      "majority_hyp": hk[int(np.argmax(ov[i]))] if tot and len(hk) else None}
    return {
        "ref_speech_min": round(ref_any.sum() * min_, 2),
        "hyp_speech_min": round(hyp_any.sum() * min_, 2),
        "confusion": round(confused.sum() / max(labelled.sum(), 1), 4),
        "confused_min": round(confused.sum() * min_, 2),
        "missed": round((ref_any & ~hyp_any).sum() / max(ref_any.sum(), 1), 4),
        "missed_min": round((ref_any & ~hyp_any).sum() * min_, 2),
        "extra_min": round((hyp_any & ~ref_any).sum() * min_, 2),
        "n_ref": len(rk), "n_hyp": len(hk),
        "n_hyp_30s": sum(1 for b in hk if np.sum(H[b]) * GRID_S >= 30),
        "mapping": mapping, "per_hyp": per_hyp, "per_ref": per_ref,
    }


def frames(seconds):
    return int(np.ceil(seconds / GRID_S))
