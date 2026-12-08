#!/usr/bin/env python3
"""Build a blind listening page: 20 pendant clips where Parakeet (P-auto) and Whisper GGUF
(W-gguf) disagree, each with both engines' text in random order.

Usage: make_listening.py RESULTS_DIR OUT_DIR

Selection rule (also written to key.json):
- Recordings: field-A and field-B (pendant audio only).
- Windows: each recording is tiled into consecutive, non-overlapping windows of 20-30 s whose
  edges fall on W-gguf segment boundaries or on pauses of 1 s or more in P-auto's words, so
  neither engine's text is cut mid-segment. A window with fewer than 15 words in both
  engines is skipped.
- 12 by disagreement: ranked by the number of P-auto words that no other source (W-gguf,
  W-mlx, the WhisperX reference) has within the window +-2 s, then by P-auto vs W-gguf word
  disagreement (1 - 2*matched/(words P + words W)).
- 8 at random from the remaining windows (seed below).
- Text order is balanced: P-auto is Text 1 in exactly 10 clips, which 10 is random (same seed).
Audio is cut with 0.5 s padding each side to AAC mono .m4a by ffmpeg under nice -n 10.
"""
import collections
import difflib
import html
import json
import random
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import score  # noqa: E402

SEED = 20261117
N_TOP, N_RANDOM = 12, 8
MIN_S, MAX_S, MIN_WORDS, PAD = 20.0, 30.0, 15, 0.5
FFMPEG = "/opt/homebrew/bin/ffmpeg"
AUDIO = {"field-A": score.FIELD / "session-A/session-A.wav",
         "field-B": score.FIELD / "session-B/session-B.wav"}


def plain(text):
    """Same display style for both engines (lower case, no punctuation, accents kept), so
    punctuation and capitals do not reveal which engine wrote a text."""
    text = re.sub(r"[^\w\s'’-]", " ", text.lower())
    return re.sub(r"\s+", " ", text).strip()


def cut_points(p_words, w_segments, duration):
    cuts = {0.0, duration}
    for t0, t1, _ in w_segments:
        cuts.update((t0, t1))
    for (a0, a1, _), (b0, b1, _) in zip(p_words, p_words[1:]):
        if b0 - a1 >= 1.0:
            mid = (a1 + b0) / 2
            if not any(s0 < mid < s1 for s0, s1, _ in w_segments):
                cuts.add(mid)
    return sorted(cuts)


def tile(cuts):
    windows, i = [], 0
    while i < len(cuts) - 1:
        c0 = cuts[i]
        ok = [j for j in range(i + 1, len(cuts)) if MIN_S <= cuts[j] - c0 <= MAX_S]
        if ok:
            windows.append((c0, cuts[ok[-1]]))
            i = ok[-1]
        else:
            i += 1
    return windows


def main():
    R, out = Path(sys.argv[1]), Path(sys.argv[2])
    out.mkdir(exist_ok=True)
    cands = []
    for label in ("field-A", "field-B"):
        src = score.load_sources(R, label)
        p, w = src["P-auto"], src["W-gguf"]
        for c0, c1 in tile(cut_points(p["words"], w["segments"], p["audio_s"])):
            p_items = [x for x in p["words"] if c0 <= (x[0] + x[1]) / 2 < c1]
            w_items = [x for x in w["segments"] if c0 <= (x[0] + x[1]) / 2 < c1]
            p_norm = [t for x in p_items for t in score.norm_words(x[2])]
            w_norm = [t for x in w_items for t in score.norm_words(x[2])]
            if len(p_norm) < MIN_WORDS and len(w_norm) < MIN_WORDS:
                continue
            mine = collections.Counter(p_norm)
            others = [collections.Counter(t for tt, t in src[o]["tw"] if c0 - 2 <= tt < c1 + 2)
                      for o in ("W-gguf", "W-mlx", "ref")]
            unique = sum(max(0, c - max(x[t] for x in others)) for t, c in mine.items())
            m = sum(b.size for b in difflib.SequenceMatcher(
                a=p_norm, b=w_norm, autojunk=False).get_matching_blocks())
            cands.append({
                "recording": label, "start_s": round(c0, 2), "end_s": round(c1, 2),
                "p_unique_words": unique,
                "disagreement": round(1 - 2 * m / (len(p_norm) + len(w_norm)), 3),
                "words": {"P-auto": len(p_norm), "W-gguf": len(w_norm)},
                "text": {"P-auto": " ".join(x[2].strip() for x in p_items),
                         "W-gguf": " ".join(x[2].strip() for x in w_items)}})

    ranked = sorted(cands, key=lambda c: (c["p_unique_words"], c["disagreement"]), reverse=True)
    top = ranked[:N_TOP]
    for c in top:
        c["reason"] = "top disagreement"
    rng = random.Random(SEED)
    rest = [c for c in cands if c not in top]
    picks = rng.sample(rest, N_RANDOM)
    for c in picks:
        c["reason"] = "random"
    chosen = top + picks
    rng.shuffle(chosen)  # so the page order does not reveal the selection reason

    key = {"seed": SEED, "rule": __doc__.split("Selection rule (also written to key.json):")[1]
           .split("Audio is cut")[0].strip(), "candidates": len(cands), "clips": []}
    clips = []
    # balanced blind order: P-auto is Text 1 in exactly half the clips, which half is random
    p_first = [True] * (len(chosen) // 2) + [False] * (len(chosen) - len(chosen) // 2)
    rng.shuffle(p_first)
    for n, c in enumerate(chosen, 1):
        name = f"clip-{n:02d}.m4a"
        start = max(0.0, c["start_s"] - PAD)
        dur = c["end_s"] + PAD - start
        subprocess.run(["/usr/bin/nice", "-n", "10", FFMPEG, "-nostdin", "-loglevel", "error",
                        "-y", "-ss", f"{start:.2f}", "-t", f"{dur:.2f}",
                        "-i", str(AUDIO[c["recording"]]), "-ac", "1", "-c:a", "aac",
                        "-b:a", "64k", str(out / name)], check=True)
        order = ["P-auto", "W-gguf"] if p_first[n - 1] else ["W-gguf", "P-auto"]
        clips.append({"n": n, "file": name, "text1": plain(c["text"][order[0]]),
                      "text2": plain(c["text"][order[1]])})
        key["clips"].append({"clip": n, "file": name, "text1": order[0], "text2": order[1],
                             "recording": c["recording"], "start_s": c["start_s"],
                             "end_s": c["end_s"], "audio_cut_s": [round(start, 2), round(start + dur, 2)],
                             "reason": c["reason"], "p_unique_words": c["p_unique_words"],
                             "disagreement": c["disagreement"], "words": c["words"]})
    (out / "key.json").write_text(json.dumps(key, indent=1))
    (out / "index.html").write_text(page(clips), encoding="utf-8")
    print(f"{len(cands)} candidate windows; wrote {len(clips)} clips")


SCRIPT = r"""
(function () {
  var N = %d;
  var STORE = "escuchito-listening-v1";
  var answers = {};
  try { answers = JSON.parse(localStorage.getItem(STORE) || "{}"); } catch (e) { answers = {}; }
  var line = document.getElementById("answers");
  var status = document.getElementById("copy-status");
  function render() {
    var parts = [];
    for (var i = 1; i <= N; i++) { parts.push(i + ":" + (answers[i] || "-")); }
    line.value = parts.join(" ");
    var done = Object.keys(answers).length;
    document.getElementById("progress").textContent = done + " of " + N + " answered";
  }
  var inputs = document.querySelectorAll("input[type=radio]");
  for (var k = 0; k < inputs.length; k++) {
    var el = inputs[k];
    if (answers[el.dataset.clip] === el.value) { el.checked = true; }
    el.addEventListener("change", function (ev) {
      answers[ev.target.dataset.clip] = ev.target.value;
      try { localStorage.setItem(STORE, JSON.stringify(answers)); } catch (e) {}
      render();
    });
  }
  document.getElementById("copy").addEventListener("click", function () {
    line.select();
    var ok = false;
    try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(line.value).then(function () {
        status.textContent = "Copied.";
      }, function () { status.textContent = ok ? "Copied." : "Select the line and copy it by hand."; });
    } else {
      status.textContent = ok ? "Copied." : "Select the line and copy it by hand.";
    }
  });
  render();
})();
"""

CSS = """
body { font: 16px/1.5 -apple-system, "Helvetica Neue", Arial, sans-serif; color: #1d1d1f;
       background: #fafafa; margin: 0; }
main { max-width: 1200px; margin: 0 auto; padding: 24px 32px 48px; }
h1 { font-size: 24px; margin: 0 0 8px; }
.lead { margin: 0 0 4px; color: #333; }
.key { margin: 0 0 24px; color: #555; font-size: 14px; }
section { background: #fff; border: 1px solid #ddd; border-radius: 8px; padding: 16px 20px;
          margin: 0 0 20px; }
h2 { font-size: 18px; margin: 0 0 10px; }
audio { width: 100%; margin: 0 0 12px; }
.texts { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }
.text { background: #f4f6f8; border-radius: 6px; padding: 10px 14px; }
.text h3 { font-size: 14px; margin: 0 0 6px; color: #444; text-transform: uppercase;
           letter-spacing: .04em; }
.text p { margin: 0; white-space: pre-wrap; }
fieldset { border: 0; padding: 0; margin: 12px 0 0; display: flex; flex-wrap: wrap; gap: 8px 20px; }
label { cursor: pointer; }
.bottom { position: sticky; bottom: 0; background: #fff; border-top: 1px solid #ccc;
          padding: 12px 32px; }
.bottom .row { max-width: 1200px; margin: 0 auto; display: flex; gap: 12px; align-items: center; }
#answers { flex: 1; font: 14px ui-monospace, Menlo, monospace; padding: 6px 8px; }
button { font: inherit; padding: 6px 16px; cursor: pointer; }
#progress, #copy-status { font-size: 14px; color: #555; white-space: nowrap; }
"""


def page(clips):
    choices = [("A", "Text 1 is closer to what was said"), ("B", "Text 2 is closer"),
               ("S", "About the same"), ("W", "Both are wrong")]
    blocks = []
    for c in clips:
        radios = "".join(
            f'<label><input type="radio" name="c{c["n"]}" value="{v}" data-clip="{c["n"]}"> '
            f'{html.escape(t)}</label>' for v, t in choices)
        blocks.append(f"""<section>
<h2>Clip {c["n"]}</h2>
<audio controls preload="none" src="{c["file"]}"></audio>
<div class="texts">
<div class="text"><h3>Text 1</h3><p>{html.escape(c["text1"]) or "<em>(no text)</em>"}</p></div>
<div class="text"><h3>Text 2</h3><p>{html.escape(c["text2"]) or "<em>(no text)</em>"}</p></div>
</div>
<fieldset>{radios}</fieldset>
</section>""")
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Listening check: 20 clips</title>
<style>{CSS}</style>
</head>
<body>
<main>
<h1>Listening check: 20 clips</h1>
<p class="lead">Listen to each clip once or twice and pick the text closer to what was actually said; extra "um" and repeated words count as correct if they were said.</p>
<p class="key">Answers line: A = Text 1 closer, B = Text 2 closer, S = about the same, W = both wrong, - = not answered yet. Both texts are shown in lower case without punctuation. Your answers are kept in this browser if you reload.</p>
{chr(10).join(blocks)}
</main>
<div class="bottom"><div class="row">
<span id="progress"></span>
<input id="answers" type="text" readonly aria-label="Your answers">
<button id="copy" type="button">Copy</button>
<span id="copy-status"></span>
</div></div>
<script>{SCRIPT % len(clips)}</script>
</body>
</html>
"""


if __name__ == "__main__":
    main()
