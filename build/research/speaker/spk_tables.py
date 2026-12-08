#!/usr/bin/env python3
"""Turn results/speaker/scores.json into the markdown tables for RESULT.md.

Usage: spk_tables.py RESULTS_DIR   (writes RESULTS_DIR/tables.md)
"""
import json
import os
import sys


def pc(x, d=1):
    return "-" if x is None else f"{100 * x:.{d}f}%"


def num(x, d=1):
    return "-" if x is None else f"{x:.{d}f}"


def table(head, rows):
    out = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    out += ["| " + " | ".join(str(c) for c in r) + " |" for r in rows]
    return "\n".join(out) + "\n"


def main():
    res = sys.argv[1]
    with open(os.path.join(res, "scores.json")) as f:
        s = json.load(f)
    md = []

    # ---- measure 1
    m1 = s["m1_labelling"]
    for level in ("vs_reference", "vs_persons"):
        rows = []
        for label in ("pilot", "field-B", "field-A", "meeting-1", "field-B-kept"):
            for c, r in sorted(m1.get(label, {}).get(level, {}).items()):
                rows.append([label, c, pc(r["confusion"]), pc(r["missed"]), num(r["missed_min"], 2),
                             num(r["extra_min"], 2), r["n_hyp"], r["n_hyp_30s"], r["n_ref"],
                             num(r["ref_speech_min"], 1), num(r["hyp_speech_min"], 1)])
        title = ("reference labels as written" if level == "vs_reference"
                 else "reference labels merged into the people they were resolved to")
        md.append(f"### 1. Labelling against the reference ({title})\n")
        md.append(table(["recording", "candidate", "confusion", "missed", "missed min", "extra min",
                         "speakers found", "found with >=30 s", "reference labels", "ref speech min",
                         "candidate speech min"], rows))
    rows = []
    for label in ("pilot", "field-B", "field-A", "meeting-1", "field-B-kept"):
        for c, r in sorted(m1.get(label, {}).get("vs_persons", {}).items()):
            for k, v in sorted(r["per_ref"].items()):
                rows.append([label, c, "ref " + k, num(v["min"], 1), pc(v["coverage"]), "-", v["majority_hyp"]])
            for k, v in sorted(r["per_hyp"].items(), key=lambda kv: -kv[1]["min"]):
                if v["min"] >= 0.5:
                    rows.append([label, c, "cand " + k, num(v["min"], 1), "-", pc(v["purity"]), v["majority_ref"]])
    md.append("### 1b. Purity (candidate speakers with >=30 s) and coverage (reference people)\n")
    md.append(table(["recording", "candidate", "speaker", "minutes", "coverage", "purity", "majority match"], rows))
    rows = []
    for label in ("pilot", "field-B", "field-A", "memo-1", "meeting-1"):
        for pair, r in sorted(m1.get(label, {}).get("candidate_pairs", {}).items()):
            rows.append([label, pair, pc(r["confusion"]), pc(r["missed"]), num(r["extra_min"], 2),
                         r["n_ref"], r["n_hyp"]])
    md.append("### 1c. Candidate against candidate (first named is treated as the reference)\n")
    md.append(table(["recording", "pair", "confusion", "missed", "extra min", "speakers (first)",
                     "speakers (second)"], rows))

    # ---- measure 2
    m2 = s["m2_above_four"]
    md.append(f"### 2. Above four speakers\n\nSortformer `diarize_info`: {m2.get('diarize_info')}\n")
    rows = [[c, r["n_hyp"], r["n_hyp_30s"], ", ".join(f"{x:.1f}" for x in r["minutes_sorted"][:8])]
            for c, r in sorted(m2.get("meeting-1", {}).items())]
    md.append(table(["candidate (meeting-1)", "speakers found", "with >=30 s", "minutes per speaker (top 8)"], rows))
    syn = m2.get("synth-1", {})
    if "build" in syn:
        b = syn["build"]
        md.append(f"Synthetic recording: {b['n_people']} people, {b['audio_s'] / 60:.1f} min, seed {b['seed']}; "
                  + "; ".join(f"{p}: {v['turns']} turns from {v['device']}" for p, v in b["people"].items()) + "\n")
        rows = [[c, pc(r["confusion"]), pc(r["missed"]), r["n_hyp"], r["n_hyp_30s"], r["n_ref"]]
                for c, r in sorted(syn.items()) if c != "build"]
        md.append(table(["candidate (synthetic)", "confusion", "missed", "speakers found", "with >=30 s",
                         "people"], rows))

    # ---- measure 3
    rows = []
    for c, per in sorted(s["m3_stability"].items()):
        for p, v in sorted(per.items()):
            rows.append([c, p, v["stretches"], v["switches"], num(v["switches_per_hour"]),
                         pc(v["top_label_share"]), " ".join(str(x) for x in v["switches_per_10min"])])
    md.append("### 3. Stability over field-A (whole-file runs)\n")
    md.append(table(["candidate", "person", "turns", "label switches", "per hour", "turns with top label",
                     "switches per 10-min block"], rows))

    # ---- measure 4
    m4 = s["m4_pieces"]
    rows = []
    for key, e in sorted(m4.items()):
        a = e.get("at_threshold", {})
        vr, vw = a.get("vs_reference_persons", {}), a.get("vs_whole_run", {})
        lp = a.get("labelling_vs_persons", {})
        rows.append([key, e["link_model"], e["threshold"], e["pieces"], e["piece_speakers"],
                     a.get("global_speakers"),
                     f"{vr.get('link_right', '-')}/{vr.get('link_wrong', '-')}/{vr.get('new_right', '-')}/{vr.get('new_wrong', '-')}",
                     pc(vr.get("right_share")), pc(vr.get("right_share_by_minutes")),
                     pc(vw.get("right_share")), pc(lp.get("confusion")), pc(lp.get("missed"))])
    md.append("### 4. Pieces and linking on field-A\n")
    md.append(table(["run", "link model", "threshold", "pieces", "piece speakers", "linked speakers",
                     "vs people: link right/wrong, new right/wrong", "right (vs people)",
                     "right by minutes", "right (vs whole run)", "confusion after linking", "missed"], rows))
    rows = []
    for key, e in sorted(m4.items()):
        for th, r in sorted(e["sweep"].items()):
            vr = r.get("vs_reference_persons", {})
            rows.append([key, th, r["global_speakers"], pc(vr.get("right_share")),
                         pc(r.get("vs_whole_run", {}).get("right_share")),
                         pc(r.get("labelling_vs_persons", {}).get("confusion"))])
    md.append("Link threshold sweep:\n")
    md.append(table(["run", "threshold", "linked speakers", "right (vs people)", "right (vs whole run)",
                     "confusion after linking"], rows))

    # ---- measure 5
    m5 = s["m5_voiceprints"]
    md.append(f"### 5. Voice matching\n\nPeople and recordings with samples: {m5.get('people')}\n")
    rows = []
    for m, mo in sorted(m5.get("per_model", {}).items()):
        for L, r in sorted(mo["by_length"].items(), key=lambda kv: int(kv[0])):
            for cat, v in r["spread"].items():
                for who in ("same_person", "different_person"):
                    x = v[who]
                    if x:
                        rows.append([m, L, cat, who, num(x["p5"], 3), num(x["median"], 3), num(x["p95"], 3), x["n"]])
    md.append(table(["model", "sample s", "pairs", "who", "p5", "median", "p95", "pairs n"], rows))
    rows = []
    for m, mo in sorted(m5.get("per_model", {}).items()):
        for L, r in sorted(mo["by_length"].items(), key=lambda kv: int(kv[0])):
            for scope in ("all_pairs", "inside", "cross_recording"):
                v = r[scope]
                rows.append([m, L, scope, pc(v["eer"]), num(v["eer_threshold"], 3), pc(v["far_at_frr10"]),
                             num(v["threshold_frr10"], 3), num(v["threshold_far1"], 3), v["n_same"], v["n_diff"]])
    md.append(table(["model", "sample s", "pairs", "equal error", "EER threshold", "false accepts at 10% false rejects",
                     "threshold at 10% FR", "threshold at 1% FA", "same pairs", "different pairs"], rows))
    rows = []
    for m, mo in sorted(m5.get("per_model", {}).items()):
        for tname, o in mo["suggestion"]["outcomes"].items():
            rows.append([m, tname, num(o["threshold"], 3), o["right"], o["wrong"], o["correctly_absent"], o["missed"],
                         ", ".join(num(x, 3) for x in o["wrong_margins"]) or "-",
                         num(min([x for x in o["right_margins"] if x is not None], default=None), 3)])
    md.append("Suggestion trial:\n")
    md.append(table(["model", "threshold rule", "threshold", "right", "wrong", "correctly absent",
                     "missed (enrolled, no suggestion)", "margins of wrong suggestions", "smallest margin of a right one"], rows))

    # ---- measure 6
    rows = []
    for label, per in s["m6_pairing"].items():
        for c, r in per.items():
            w = r["whisper_segments"]
            rows.append([label, c, r["words"], pc(r["no_turn"]), pc(r["match_ref"]), r["judged"],
                         r["speaker_changes"], r["mid_sentence_changes"], num(r["mid_sentence_per_hour"]),
                         pc(w["second_speaker_over_20pct"]), w["with_a_speaker"]])
    md.append("### 6. Pairing turns with the transcript (Parakeet words, Whisper GGUF segments)\n")
    md.append(table(["recording", "candidate", "words", "in no turn", "speaker matches reference",
                     "words judged", "speaker changes", "mid-sentence changes", "per hour",
                     "Whisper segments with 2nd speaker >20%", "segments with a speaker"], rows))

    # ---- measure 7
    rows = []
    for label, per in s["m7_naming_clip"].items():
        for c, r in per.items():
            for scope in ("persons.all", "persons.speakers_30s"):
                v = r[scope]
                rows.append([label, c, scope.split(".")[1], v["clips"], pc(v["one_ref_speaker"]), pc(v["two_or_more"]),
                             pc(v["under_3s_speech"]), pc(v["under_3s_bridged"])])
    md.append("### 7. Naming clip (middle 5 s of the speaker's longest solo turn)\n")
    md.append(table(["recording", "candidate", "speakers", "clips", "one reference person", "two or more",
                     "<3 s speech (word spans)", "<3 s speech (pauses <=0.3 s bridged)"], rows))

    # ---- measure 8
    rows = []
    for job, r in sorted(s["m8_speed"].items()):
        rows.append([job, r["mode"], num(r["wall_s"]), "-" if r["x_realtime"] is None else f"{r['x_realtime']}x",
                     num(r["load_s"], 2), num(r["peak_mb"], 0), num(r.get("max_rss_mb"), 0), r["threads"], num(r["load_avg_start"], 0),
                     r["returncode"] if not r["killed_above_mb"] else f"stopped >{r['killed_above_mb']:.0f} MB"])
    md.append("### 8. Speed and peak memory\n")
    md.append(table(["job", "mode", "wall s", "audio s per wall s", "model load s", "peak footprint MB",
                     "own peak RSS MB", "threads", "load avg at start", "exit"], rows))
    with open(os.path.join(res, "tables.md"), "w") as f:
        f.write("\n".join(md))
    print("wrote", os.path.join(res, "tables.md"))


if __name__ == "__main__":
    main()
