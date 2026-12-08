#!/usr/bin/env python3
"""How often does Apple's on-device model refuse a real transcript?

Runs the helper the app already bundles (bin/escuchito-summarize) over a sample of the
library's transcripts, one chunk each, shaped the way review.analyze shapes them. It prints
counts and error categories only: never transcript text, titles, names or the model's output.
Nothing leaves this Mac: the helper calls Apple's on-device model.
"""
import collections, json, os, pathlib, random, re, subprocess, sys, time

HELPER = "/Applications/Escuchito.app/Contents/Resources/core/_internal/bin/escuchito-summarize"
# Local inputs come from the environment (README.md): the transcripts library and the
# probe's working folder. Neither is committed.
LIB = pathlib.Path(os.environ["RESEARCH_LIBRARY_DIR"])
OUT = pathlib.Path(os.environ["RESEARCH_PROBE_DIR"]) / "results/apple-summary"
SAMPLE = int(sys.argv[1]) if len(sys.argv) > 1 else 60
CHUNK = 4500

NOTICE = re.compile(r"^\s*\[(?:QUARANTINED|DISCARDED|TRANSCRIPTION FAILED|PAUSED\]|SOURCE |MARKED |TRUNCATED|truncated)")
HEADER = re.compile(r"^(# .* - \d{4}-\d{2}-\d{2} \d{2}:\d{2}$|[-*] (Captured|Duration|Language \(auto-detected\)|Transcribed with):)")


def conversation_text(text):
    text = re.sub(r"\A---\r?\n.*?\r?\n---\r?\n", "", text, count=1, flags=re.S)
    return "\n".join(l for l in text.splitlines() if l.strip() and not NOTICE.match(l) and not HEADER.match(l))


def language_of(text):
    m = re.search(r"Language \(auto-detected\): (\w+)", text)
    return m.group(1) if m else "unknown"


def classify(stdout, returncode):
    try:
        d = json.loads(stdout)
    except ValueError:
        return "no-json"
    if "error" in d:
        e = str(d["error"])
        for key in ("guardrailViolation", "refusal", "exceededContextWindowSize", "unsupportedLanguageOrLocale",
                    "assetsUnavailable", "rateLimited", "concurrentRequests", "decodingFailure", "unavailable"):
            if key.lower() in e.lower():
                return "error:" + key
        return "error:other(" + re.sub(r"[^A-Za-z]+", " ", e)[:40].strip() + ")"
    ok = isinstance(d.get("summary"), str) and d["summary"].strip() and isinstance(d.get("title"), str)
    return "ok" if ok else "empty-result"


def main():
    OUT.mkdir(parents=True, exist_ok=True)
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
    sample = items[:SAMPLE]
    print(f"library files {len(files)}; with 120+ words {len(items)}; sampled {len(sample)}", flush=True)
    tally = collections.Counter()
    by_lang = collections.defaultdict(collections.Counter)
    rows, t0 = [], time.time()
    for i, (f, lang, body, words) in enumerate(sample, 1):
        start = 0 if len(body) <= CHUNK else random.randrange(0, len(body) - CHUNK)
        chunk = body[start:start + CHUNK]
        t = time.time()
        try:
            p = subprocess.run([HELPER], input=json.dumps({"text": chunk, "language": "en"}), capture_output=True,
                               text=True, timeout=180)
            outcome = classify(p.stdout, p.returncode)
        except subprocess.TimeoutExpired:
            outcome = "timeout"
        dt = time.time() - t
        tally[outcome] += 1
        by_lang[lang][outcome] += 1
        rows.append({"n": i, "lang": lang, "words": words, "chunk_chars": len(chunk), "outcome": outcome, "seconds": round(dt, 1)})
        print(f"{i:3d}/{len(sample)} lang={lang} chars={len(chunk)} {dt:5.1f}s {outcome}", flush=True)
    (OUT / "rows.json").write_text(json.dumps(rows, indent=1))
    print("\nTOTAL", dict(tally), f"in {time.time() - t0:.0f}s")
    for lang, c in sorted(by_lang.items()):
        print("  ", lang, dict(c))


if __name__ == "__main__":
    main()
