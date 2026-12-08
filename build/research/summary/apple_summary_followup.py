#!/usr/bin/env python3
"""Follow-up to apple_summary_probe.py: why did some transcripts get no summary, and does a
smaller piece fix it?

Rebuilds yesterday's sample exactly (same seed, same order, same chunk starts), checks it
against results/apple-summary/rows.json, then for every row that failed:
  - runs the same chunk again (is the failure repeatable?);
  - for "exceededContextWindowSize": tries the first 3000, then 2000, then 1200 characters;
  - for "unsupportedLanguageOrLocale" and "refusal": tries each half, and the whole chunk
    with the language argument set to "es".
It prints counts, sizes and categories only: never transcript text, titles, names or the
model's output. Nothing leaves this Mac: the helper calls Apple's on-device model.
"""
import collections, json, pathlib, random, re, statistics, subprocess, sys, time

sys.path.insert(0, str(pathlib.Path(__file__).parent))
from apple_summary_probe import HELPER, LIB, OUT, CHUNK, conversation_text, language_of, classify

ES = set("el la los las de que y en un una por para con no es se lo le su al del como pero más mas "
         "esta está este eso esto muy también tambien porque cuando donde qué si ya hay ser fue son "
         "tiene tengo vamos bueno entonces ahí aqui aquí nos ellos nosotros".split())
EN = set("the and of to a in that is it for on with as was are be this have not but they you we at "
         "from or an will would there their what so if about which when can like just know think "
         "yeah okay right going gonna really because".split())


def stats(chunk):
    words = re.findall(r"[^\W\d_]+", chunk.lower())
    es = sum(w in ES for w in words)
    en = sum(w in EN for w in words)
    lines = [l for l in chunk.splitlines() if l.strip()]
    return {"chars": len(chunk), "words": len(chunk.split()), "lines": len(lines),
            "es_share": round(es / max(1, es + en), 2),
            "digit_share": round(sum(c.isdigit() for c in chunk) / max(1, len(chunk)), 3),
            "longest_word": max((len(w) for w in chunk.split()), default=0)}


def run(text, language="en"):
    t = time.time()
    try:
        p = subprocess.run([HELPER], input=json.dumps({"text": text, "language": language}),
                           capture_output=True, text=True, timeout=180)
        outcome = classify(p.stdout, p.returncode)
        out_chars = len(p.stdout)
    except subprocess.TimeoutExpired:
        outcome, out_chars = "timeout", 0
    return outcome, round(time.time() - t, 1), out_chars


def main():
    files = sorted(LIB.glob("*.md"))
    items = []
    for f in files:
        raw = f.read_text(encoding="utf-8", errors="replace")
        body = conversation_text(raw)
        words = len(body.split())
        if words >= 120:
            items.append((f, language_of(raw), body, words))
    random.seed(20261117)
    random.shuffle(items)
    sample = items[:60]
    chunks = []
    for f, lang, body, words in sample:
        start = 0 if len(body) <= CHUNK else random.randrange(0, len(body) - CHUNK)
        chunks.append((lang, words, body[start:start + CHUNK], len(body)))
    rows = json.loads((OUT / "rows.json").read_text())
    same = len(rows) == len(chunks) and all(
        r["lang"] == c[0] and r["words"] == c[1] and r["chunk_chars"] == len(c[2]) for r, c in zip(rows, chunks))
    print(f"library files {len(files)}; with 120+ words {len(items)}; sample rebuilt identically: {same}", flush=True)
    if not same:
        print("The library changed since the first run, so the failed chunks cannot be rebuilt. Stopping.")
        return

    ok_stats = [stats(c[2]) for r, c in zip(rows, chunks) if r["outcome"] == "ok"]
    for key in ("words", "lines", "es_share", "digit_share"):
        vals = sorted(s[key] for s in ok_stats)
        print(f"ok rows ({len(vals)}): {key} median {statistics.median(vals)}, min {vals[0]}, max {vals[-1]}", flush=True)

    out, tally = [], collections.Counter()
    for r, c in zip(rows, chunks):
        if r["outcome"] == "ok":
            continue
        lang, words, chunk, body_chars = c
        rec = {"n": r["n"], "lang": lang, "first": r["outcome"], "first_seconds": r["seconds"],
               "body_chars": body_chars, "stats": stats(chunk), "tries": []}

        def attempt(label, text, language="en"):
            outcome, secs, out_chars = run(text, language)
            rec["tries"].append({"try": label, "chars": len(text), "outcome": outcome, "seconds": secs,
                                 "reply_chars": out_chars})
            print(f"  n={r['n']:2d} {label:12s} chars={len(text):4d} {secs:5.1f}s {outcome}", flush=True)
            return outcome

        print(f"n={r['n']} lang={lang} first={r['outcome']} stats={rec['stats']}", flush=True)
        again = attempt("same", chunk)
        if "exceededContextWindowSize" in r["outcome"]:
            fixed = "same" if again == "ok" else None
            for size in (3000, 2000, 1200):
                if fixed:
                    break
                if attempt(f"first{size}", chunk[:size]) == "ok":
                    fixed = f"first{size}"
            rec["fixed_by"] = fixed or "none"
        else:
            half = len(chunk) // 2
            a = attempt("half-1", chunk[:half])
            b = attempt("half-2", chunk[half:])
            es = attempt("lang=es", chunk, "es")
            rec["half_stats"] = [stats(chunk[:half]), stats(chunk[half:])]
            rec["fixed_by"] = ("same" if again == "ok" else "lang=es" if es == "ok"
                               else "halves" if a == "ok" and b == "ok" else "none")
        tally[(r["outcome"], rec["fixed_by"])] += 1
        out.append(rec)
        (OUT / "followup.json").write_text(json.dumps(out, indent=1))
    print("\nSUMMARY (first outcome, what fixed it): count")
    for (first, fixed), n in sorted(tally.items()):
        print(f"  {first:38s} {fixed:10s} {n}")


if __name__ == "__main__":
    main()
