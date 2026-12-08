#!/usr/bin/env python3
"""Build one synthetic recording of about 12 minutes from single-speaker stretches of
as many different people as the material gives, to test labelling above four speakers.

Usage: spk_synth.py RESULTS_DIR [--minutes 12] [--seed 17] [--min-other-s 120]

People and their speech come from RESULTS_DIR/identities.json and the speaker source
each recording's voiceprints used (the reference, or a candidate's turns). Each person's
material comes from the one recording where they have the most solo speech. "Other
voice" labels with at least --min-other-s seconds of solo speech count as further
people. Turns are 10 to 20 s (uniform, fixed seed), built from consecutive solo
stretches of 3 s or more of one person, never reusing audio; each turn is scaled to the
same loudness (RMS) so level alone does not give the speaker away; turns are shuffled
with the fixed seed so no person speaks twice in a row, with 0.4 s of silence between.
Writes RESULTS_DIR/synth/synth-1.wav and synth-1.json (truth turns: start, end, person,
and the source recording label and times; no names).
"""
import argparse
import json
import os
import sys
import wave

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import numpy as np  # noqa: E402

from spk_common import RECORDINGS, SAMPLE_RATE, load_reference, read_wav  # noqa: E402
from spk_voiceprints import speaker_stretches  # noqa: E402

GAP_S = 0.4
TARGET_RMS = 0.05
MIN_STRETCH_S = 3.0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("results")
    ap.add_argument("--minutes", type=float, default=12)
    ap.add_argument("--seed", type=int, default=17)
    ap.add_argument("--min-other-s", type=float, default=120)
    a = ap.parse_args()
    rng = np.random.default_rng(a.seed)
    with open(os.path.join(a.results, "identities.json")) as f:
        ident = json.load(f)

    # each person's solo stretches per recording
    material = {}
    for rec, roles in ident["roles"].items():
        src = ident["sources"][rec]
        if src == "reference":
            turns = load_reference(rec)
        else:
            with open(os.path.join(a.results, "voiceprints", src)) as f:
                turns = [t[:3] for t in json.load(f)["turns"]]
        turns = [[s, e, str(k)] for s, e, k in turns]
        for spk, spans in speaker_stretches(turns).items():
            person = roles.get(spk, "unresolved")
            if person == "unresolved":
                continue
            if person == "other voice":
                person = f"other-{rec}-{spk}"
            spans = [x for x in spans if x[1] - x[0] >= MIN_STRETCH_S]
            tot = sum(e - s for s, e in spans)
            if person.startswith("other-") and tot < a.min_other_s:
                continue
            if tot > material.get(person, (None, None, 0))[2]:
                material[person] = (rec, spans, tot)
    people = sorted(material)
    n_turns = int(a.minutes * 60 / 15)
    per = {p: n_turns // len(people) + (1 if i < n_turns % len(people) else 0) for i, p in enumerate(people)}

    pieces, cache = [], {}
    for p in people:
        rec, spans, _ = material[p]
        if rec not in cache:
            cache[rec] = read_wav(RECORDINGS[rec]["audio"])
        pcm = cache[rec]
        order = list(range(len(spans)))
        start = int(rng.integers(len(order)))
        order = order[start:] + order[:start]
        i = 0
        for _ in range(per[p]):
            want = float(rng.uniform(10, 20))
            parts, have, src = [], 0.0, []
            while have < want and i < len(order):
                s, e = spans[order[i]]
                take = min(e - s, want - have)
                parts.append(pcm[int(s * SAMPLE_RATE):int((s + take) * SAMPLE_RATE)])
                src.append([round(s, 2), round(s + take, 2)])
                have += take
                if take < e - s:
                    spans[order[i]] = [s + take, e]
                else:
                    i += 1
            if have < 10:
                break
            audio = np.concatenate(parts)
            audio = audio * (TARGET_RMS / (np.sqrt(np.mean(audio ** 2)) + 1e-9))
            pieces.append({"person": p, "audio": np.clip(audio, -1, 1), "source": rec, "spans": src})
    # shuffle, then repair any same-person neighbours by swapping
    idx = list(rng.permutation(len(pieces)))
    for _ in range(200):
        bad = [j for j in range(1, len(idx)) if pieces[idx[j]]["person"] == pieces[idx[j - 1]]["person"]]
        if not bad:
            break
        j = bad[0]
        k = int(rng.integers(len(idx)))
        idx[j], idx[k] = idx[k], idx[j]
    gap = np.zeros(int(GAP_S * SAMPLE_RATE), np.float32)
    out_audio, turns, t = [], [], 0.0
    for j in idx:
        x = pieces[j]
        d = len(x["audio"]) / SAMPLE_RATE
        turns.append([round(t, 3), round(t + d, 3), x["person"], x["source"], x["spans"]])
        out_audio += [x["audio"], gap]
        t += d + GAP_S
    pcm16 = (np.concatenate(out_audio) * 32767).astype(np.int16)
    os.makedirs(os.path.join(a.results, "synth"), exist_ok=True)
    with wave.open(os.path.join(a.results, "synth", "synth-1.wav"), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(pcm16.tobytes())
    meta = {"seed": a.seed, "people": {p: {"source": material[p][0], "device": RECORDINGS[material[p][0]]["device"],
                                           "turns": sum(1 for x in turns if x[2] == p)} for p in people},
            "n_people": len(people), "audio_s": round(t, 1),
            "turns": [x[:3] for x in turns], "turn_sources": [x[3:] for x in turns]}
    with open(os.path.join(a.results, "synth", "synth-1.json"), "w") as f:
        json.dump(meta, f, indent=0)
    print(json.dumps({k: meta[k] for k in ("people", "n_people", "audio_s")}, indent=1))


if __name__ == "__main__":
    main()
