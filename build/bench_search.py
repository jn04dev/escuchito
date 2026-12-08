#!/usr/bin/env python3
"""SAT-16, search speed: build the 5,000-recording store of NFR-4 and time the library.

NFR-4: on a store of 5,000 recordings and one million words, a search answers within
200 ms at the 95th percentile, the first screen shows within 1 second of opening, and a
2,000-line recording opens within 300 ms. This script builds that store from synthetic
words (made-up syllables and a few short function words; no audio, no transcript, no
name): exactly one million words in 5,000 recordings, one of 2,000 lines among them, with
speakers and word timings on part of it, and a summarised review record of typical size
(about 1.5 KB) on each, since every read of the list parses each record. It runs the
index's first fill, counts the words the index holds (the run fails below one million),
then times through the library's own handlers (``library.service``), each on a fresh
connection as the app opens one per call:

* the first screen, first, before anything has read the store: ``library.days`` (the
  first page) and ``library.calendar`` (this month), as NFR-4's "within 1 second of opening";
* 200 searches: single words across the vocabulary, two words, a date or a person with a
  word, a person or a date alone, and a few of the commonest words;
* the open: ``library.recording`` of the 2,000-line recording, five times, the slowest kept.

Each figure is wall-clock time, the measure NFR-4 names; the process's CPU time is
printed beside it, so a figure inflated by a busy machine can be told from a slow one.

The store goes in ``--dir`` (a new temporary folder when omitted, removed afterwards);
PD-5's guard refuses the real home. Exit status 0 when all three numbers pass.

    python build/bench_search.py [--dir <scratch folder>] [--seed 7]
"""
from __future__ import annotations

import argparse
import json
import random
import shutil
import statistics
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
from escuchito_core import services  # noqa: E402
from escuchito_core.config import Paths  # noqa: E402
from escuchito_core.db import open_db  # noqa: E402
from escuchito_core.library import days, index, service  # noqa: E402
from escuchito_core.settings import Settings  # noqa: E402

RECORDINGS = 5000
WORDS = 1_000_000
BIG_LINES = 2000
COMMON = ("the", "a", "de", "la", "and", "y", "to", "en", "is", "que", "of", "el")
SYLLABLES = ("ba", "be", "bi", "bo", "ca", "co", "da", "de", "fa", "fi", "ga", "go", "la", "le", "li",
             "lo", "ma", "me", "mi", "mo", "na", "ne", "no", "pa", "pe", "ra", "re", "ri", "sa", "se",
             "si", "so", "ta", "te", "ti", "to", "va", "ve", "za", "ño", "ción", "rá", "té", "lú")
PEOPLE = ("Person Alpha", "Person Bravo", "Person Charlie", "Person Delta", "Person Echo",
          "Person Foxtrot", "Person Golf", "Person Hotel", "Person India", "Person Juliet")
LIMITS = {"search_p95_ms": 200.0, "first_screen_ms": 1000.0, "open_ms": 300.0}


def vocabulary(rng: random.Random, size: int = 20000) -> list:
    words = set()
    while len(words) < size:
        words.add("".join(rng.choice(SYLLABLES) for _ in range(rng.randint(2, 4))))
    return sorted(words)


def zipf_picker(rng: random.Random, vocab: list):
    weights = [1.0 / (rank + 10) for rank in range(len(vocab))]
    cumulative, total = [], 0.0
    for w in weights:
        total += w
        cumulative.append(total)

    def pick(n):
        return rng.choices(vocab, cum_weights=cumulative, k=n)
    return pick


def plan(rng: random.Random) -> list:
    """The word count of each line of each recording: ``WORDS`` words in all, exactly, with
    the 2,000-line recording at ``RECORDINGS // 2``; every line keeps 6 to 14 words."""
    per_recording = (WORDS - BIG_LINES * 10) // (RECORDINGS - 1)
    lines = [[rng.randint(6, 14) for _ in range(BIG_LINES if n == RECORDINGS // 2
                                               else max(1, round(rng.gauss(per_recording, 60) / 10)))]
             for n in range(RECORDINGS)]
    total = sum(map(sum, lines))
    while total != WORDS:        # one word at a time, on a line with room for it
        line = rng.choice(lines)
        at, step = rng.randrange(len(line)), (1 if total < WORDS else -1)
        if 6 <= line[at] + step <= 14:
            line[at] += step
            total += step
    return lines


def review_record(pick, stamp: str) -> str:
    """A summarised ``review.<id>`` record of typical size: a title, a summary of about 180
    words, topics and the analysis fields the summary loop writes."""
    return json.dumps({"title": " ".join(pick(6)).capitalize(), "summary": " ".join(pick(180)) + ".",
                       "topics": [" ".join(pick(2)) for _ in range(3)], "participants": [],
                       "analysis_status": "done", "analysis_chunks": 1, "analysis_error": "",
                       "analysis_pieces": [], "analysis_input_version": 2, "analysed_at": stamp},
                      ensure_ascii=False)


def build(paths: Paths, rng: random.Random) -> int:
    """Fill the store; returns the id of the 2,000-line recording."""
    vocab = vocabulary(rng)
    pick = zipf_picker(rng, vocab)
    counts = plan(rng)
    conn = open_db(paths.store)
    now = datetime.now().replace(microsecond=0)
    people = [conn.execute("INSERT INTO people(name, name_key, created_at, updated_at) VALUES (?,?,?,?)",
                           (name, name.casefold(), now.isoformat(), now.isoformat())).lastrowid for name in PEOPLE]
    conn.execute("BEGIN")
    big = None
    for n, line_words in enumerate(counts):
        started = now - timedelta(minutes=rng.randint(0, 730 * 24 * 60))
        stamp = started.isoformat() + "-07:00"
        kind = rng.choice(("live", "live", "offline", "ingest"))
        sid = conn.execute(
            "INSERT INTO sessions(uuid, kind, status, started_at, ended_at, created_at, updated_at, transcript_path, "
            "transcript_sha256) VALUES (?,?,?,?,?,?,?,?,?)",
            (f"bench{n:05d}", kind, "published", stamp, stamp, stamp, stamp,
             f"/bench/{started:%Y-%m-%d %H%M} - recording {n}.md", f"sha{n}")).lastrowid
        if n == RECORDINGS // 2:
            big = sid
        clock, asr, words = 0.0, [], []
        for count in line_words:
            text_words = pick(count)
            for i, w in enumerate(text_words):
                if rng.random() < 0.25:
                    text_words[i] = rng.choice(COMMON)
            length = len(text_words) * 0.4
            asr.append([clock, clock + length, " ".join(text_words), "es"])
            if sid == big:
                words.extend([clock + i * 0.4, clock + i * 0.4 + 0.35, w] for i, w in enumerate(text_words))
            clock += length + 0.3
        conn.execute("INSERT INTO segments(session_id, seq, source, status, started_at, ended_at, duration_s, "
                     "start_reason, asr_segments, asr_words) VALUES (?,?,?,?,?,?,?,?,?,?)",
                     (sid, 0, "mic", "transcribed", stamp, stamp, clock, "voice", json.dumps(asr),
                      json.dumps(words) if words else None))
        conn.execute("INSERT INTO meta(key, value) VALUES (?, ?)", (f"review.{sid}", review_record(pick, stamp)))
        if sid == big or rng.random() < 0.3:
            labels = list(range(1, rng.randint(2, 4) + 1))
            spk = [conn.execute("INSERT INTO speakers(session_id, label, person_id, talk_s, created_at) "
                                "VALUES (?,?,?,?,?)", (sid, label, rng.choice(people) if rng.random() < 0.6 else None,
                                                       1.0, stamp)).lastrowid for label in labels]
            at = 0.0
            while at < clock:
                span = rng.uniform(3.0, 25.0)
                conn.execute("INSERT INTO speaker_turns(session_id, speaker_id, start_s, end_s, source) "
                             "VALUES (?,?,?,?, 'engine')", (sid, rng.choice(spk), at, at + span))
                at += span
    conn.execute("COMMIT")
    conn.close()
    return big


def searches(rng: random.Random, vocab: list) -> list:
    content = vocab[:5000]
    out = [rng.choice(content) for _ in range(120)]
    out += [f"{rng.choice(content)} {rng.choice(content)}" for _ in range(30)]
    dates = ("october", "last week", "monday", "yesterday", "3 de octubre", "march", "this week")
    out += [f"{rng.choice(dates)} {rng.choice(content)}" for _ in range(20)]
    out += [f"{rng.choice(PEOPLE)} {rng.choice(content)}" for _ in range(15)]
    out += [rng.choice(PEOPLE) for _ in range(5)] + [rng.choice(dates) for _ in range(5)]
    out += list(COMMON[:5])
    return out


def timed(fn, cpu=None) -> float:
    """Wall-clock milliseconds of ``fn()``; its process CPU milliseconds go on ``cpu``."""
    start, used = time.perf_counter(), time.process_time()
    fn()
    if cpu is not None:
        cpu.append((time.process_time() - used) * 1000)
    return (time.perf_counter() - start) * 1000


def p95(values) -> float:
    return statistics.quantiles(values, n=20, method="inclusive")[18]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--dir", type=Path, help="a scratch folder for the store (default: a new temporary one)")
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args(argv)
    made = args.dir is None
    root = Path(tempfile.mkdtemp(prefix="bench-search-")) if made else args.dir.expanduser()
    try:
        paths = Paths(home=root / "home", transcripts_dir=root / "out")
        for name in ("escuchito.sqlite3", "escuchito.sqlite3-wal", "escuchito.sqlite3-shm"):
            (paths.home / name).unlink(missing_ok=True)
        paths.ensure_dirs()
        rng = random.Random(args.seed)
        started = time.perf_counter()
        big = build(paths, rng)
        built = time.perf_counter() - started
        settings = Settings()
        conn = open_db(paths.store)
        started = time.perf_counter()
        days.refresh(conn, settings.day_parts)
        while index.index_some(conn, 200, settings.day_parts):
            pass
        filled = time.perf_counter() - started
        words, lines = conn.execute("SELECT SUM(length(text) - length(replace(text, ' ', '')) + 1), COUNT(*) "
                                    "FROM lines_fts").fetchone()
        tick_ms = timed(lambda: index.index_some(conn, 1, settings.day_parts))
        conn.close()
        print(f"store: {RECORDINGS} recordings, {words} words (at least {WORDS}), {lines} lines; "
              f"built in {built:.1f} s, first fill (logical days and index) in {filled:.1f} s; "
              f"idle index step {tick_ms:.1f} ms")
        ctx = services.ServiceContext(conn=lambda: open_db(paths.store), paths=lambda: paths,
                                      settings=lambda: settings, jobs=None, push=lambda *a: None,
                                      blocked_reason=lambda: None, stop=threading.Event())
        call = service.handlers(ctx)
        queries = searches(random.Random(args.seed), vocabulary(random.Random(args.seed)))
        cpu_search, cpu_first, cpu_open = [], [], []
        first_days = timed(lambda: call["library.days"]({}), cpu_first)      # the first reads of the store
        first_cal = timed(lambda: call["library.calendar"]({}), cpu_first)
        call["library.search"]({"text": queries[0]})       # warm the page cache once, as an open app has
        times = [timed(lambda q=q: call["library.search"]({"text": q}), cpu_search) for q in queries]
        opened = [timed(lambda: call["library.recording"]({"id": big}), cpu_open) for _ in range(5)]
        view = call["library.recording"]({"id": big})
        line_rows = sum(1 for r in view["rows"] if r["type"] == "line")
        results = {"search_p95_ms": p95(times), "first_screen_ms": first_days + first_cal, "open_ms": max(opened)}
        print(f"searches: {len(times)}, median {statistics.median(times):.1f} ms, 95th percentile "
              f"{p95(times):.1f} ms, slowest {max(times):.1f} ms (limit 200 ms; CPU: median "
              f"{statistics.median(cpu_search):.1f} ms, 95th percentile {p95(cpu_search):.1f} ms)")
        print(f"first screen: {first_days + first_cal:.1f} ms (library.days {first_days:.1f} ms, "
              f"library.calendar {first_cal:.1f} ms; limit 1000 ms; CPU {sum(cpu_first):.1f} ms)")
        print(f"open of a {line_rows}-line recording: {max(opened):.1f} ms, slowest of 5 "
              f"(fastest {min(opened):.1f} ms; limit 300 ms; CPU slowest {max(cpu_open):.1f} ms)")
        failed = [name for name, value in results.items() if value >= LIMITS[name]]
        if words < WORDS:        # not NFR-4's store
            failed.insert(0, "words")
        print("PASS" if not failed else f"FAIL: {', '.join(failed)}")
        return 1 if failed else 0
    finally:
        if made:
            shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
