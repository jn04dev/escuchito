"""SAT-5's checker over a long run's stored lines (lane L05), with no model.

Its limits were measured on the build's runs at ``d77a02a`` (the five-minute pilot and
the 180-minute fixture, 540 turns, 18 cuts; the build's ``sat5-*-d77a02a.json``) and
replayed on them in fix round 1. The engine gives the same output for the same audio.

The live test ``test_engine_live`` runs it on the 180-minute fixture's output; its own
tests, in ``test_sat5_check``, run in the core suite.
"""
import functools
import importlib.util
import re
from collections import Counter
from difflib import SequenceMatcher
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


@functools.lru_cache(maxsize=1)
def _fold():
    spec = importlib.util.spec_from_file_location("smoke_engine", REPO / "build" / "smoke_engine.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.fold


# A turn fails when fewer than this share of its words (as a multiset) are found in the
# lines that overlap it. Measured: the lowest turn of the 180-minute run had 83.3% (1st
# percentile 86.5%, median 97.8%), the pilot's lowest 93.5%; misheard words ("Serrar
# nubes" for "Cerrar nube") are what keep a turn under 100%. 80% sits under the lowest
# turn seen, so it fails when a turn loses a fifth of its words. A turn of about six
# sentences that loses one (the language-switch drop of RULINGS R18, the engine's) can
# still pass: ``at_cuts`` is what pins words to the pieces' cuts.
COVERAGE_FLOOR = 0.80
# A turn fails when its lines hold more than this many of its own words beyond the times
# it says them. Measured: one turn of 540 held one ("la", a misheard word), none held two.
EXTRA_WORDS_MAX = 1
# The first line after a cut that falls between two turns starts within this window of
# the next turn's start. Measured: 0.20 to 0.40 s before it at all 18 cuts (Parakeet
# starts a word's time a little before the voice's onset); the window keeps 0.25 s of
# margin each side, so a piece moved over 0.45 s either way fails at every such cut; one
# moved over 0.25 s fails only at a cut whose line started near that end of 0.20 to 0.40 s.
AFTER_CUT_S = (-0.65, 0.05)
# A cut inside a turn (none in the 180-minute run: every cut fell in the gap between two
# turns) has no word time in the manifest to compare with: the cut lies in the middle of
# a pause, so speech resumes up to half that pause after it. 1.5 s allows a 3-second pause.
INSIDE_CUT_S = (-0.05, 1.5)


def _words(text: str) -> list:
    return re.findall(r"\w+", _fold()(text))


def _overlap(line, turn) -> float:
    return min(line[1], turn["end_s"]) - max(line[0], turn["start_s"])


def _tables(said, heard, free=(frozenset(), frozenset())) -> tuple:
    """``fore[i][j]``, the fewest edits that read ``heard[:j]`` as ``said[:i]``, and
    ``aft[i][j]``, ``heard[j:]`` as ``said[i:]``. Each edit is one word lost, one heard but
    not said, or one misheard. The heard words at the places in ``free[0]`` cost nothing
    when read before the first said word, those in ``free[1]`` after the last."""
    n, m = len(said), len(heard)
    fore = [[i if not j else 0 for j in range(m + 1)] for i in range(n + 1)]
    for j in range(1, m + 1):
        fore[0][j] = fore[0][j - 1] + (j - 1 not in free[0])
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            fore[i][j] = min(fore[i - 1][j] + 1, fore[i][j - 1] + 1, fore[i - 1][j - 1] + (said[i - 1] != heard[j - 1]))
    aft = [[n - i if j == m else 0 for j in range(m + 1)] for i in range(n + 1)]
    for j in range(m - 1, -1, -1):
        aft[n][j] = aft[n][j + 1] + (j not in free[1])
    for i in range(n - 1, -1, -1):
        for j in range(m - 1, -1, -1):
            aft[i][j] = min(aft[i + 1][j] + 1, aft[i][j + 1] + 1, aft[i + 1][j + 1] + (said[i] != heard[j]))
    return fore, aft


def _lost_at(said, heard, b) -> list:
    """The places in ``said`` of the words that a reading of ``heard`` with the fewest
    edits loses at place ``b`` of ``heard`` or one word either side. So a word heard but not
    said stands in for at most one lost word, and only its own: a misheard word is one edit
    at one place, where a word lost and another heard elsewhere are two. Where readings tie,
    any one that loses a word there counts, wherever the alignment put the loss (in a run
    of one word said over and over, anywhere in the run)."""
    n, m = len(said), len(heard)
    fore, aft = _tables(said, heard)
    near = range(max(0, b - 1), min(m, b + 1) + 1)
    return [i for i in range(n) if any(fore[i][j] + 1 + aft[i + 1][j] == fore[n][m] for j in near)]


def _added_at(said, heard, b, free) -> list:
    """The places in ``heard`` of the words that a reading with the fewest edits hears but
    nobody said there, at place ``b`` or one word either side: ``heard[j]`` lies between
    places ``j`` and ``j + 1``, so ``j`` runs from ``b - 2`` to ``b + 1``. A lone misheard
    word is one edit, not a word heard extra and another lost. Where readings tie, any one
    that adds a word there counts (in a run of one word said over and over, an extra copy
    anywhere in the run). ``free`` holds the places of the words that lines at each end of
    the stretch carry from a turn beyond it (``_carried``): read before the first said word
    or after the last, they cost nothing, so a tie cannot slide a word of that turn to the
    cut; one read among the stretch's words is a word heard extra like any other."""
    n, m = len(said), len(heard)
    fore, aft = _tables(said, heard, free)
    fewest = min(f + a for f, a in zip(fore[0], aft[0]))  # every reading crosses row 0
    places = range(max(0, b - 2), min(m, b + 2))
    return [j for j in places if any(fore[i][j] + 1 + aft[i][j + 1] == fewest for i in range(n + 1))]


def _carried(near, edge, lines, turns, owner, span) -> tuple:
    """The places in the heard words, at each end of the stretch, of the words that a turn
    beyond that end says and that lines reaching that turn at all carry (owned by it, or
    overlapping it, even by less than half a second, as a line that holds a turn's last
    word may), other than the two lines at the cut."""
    count = [len(_words(lines[k][2])) for k in near]
    out = []
    for side, order in enumerate((range(len(near)), range(len(near) - 1, -1, -1))):
        out_turns = range(span[0]) if side == 0 else range(span[-1] + 1, len(turns))
        places = set()
        for x in order:
            k = near[x]
            reach = [i for i in out_turns if owner[k] == i or _overlap(lines[k], turns[i]) > 0]
            if k in edge or not reach:
                break
            says = {w for i in reach for w in _words(turns[i]["text"])}
            first = sum(count[:x])
            places |= {first + y for y, w in enumerate(_words(lines[k][2])) if w in says}
        out.append(frozenset(places))
    return tuple(out)


def _at_cut(cut, lines, turns, owner) -> list:
    """A word lost or doubled where the pieces meet. The two lines that meet at the cut
    and the turns they overlap (by over half a second, or most) set the stretch checked:
    those turns, and the turns between them.
    - Lost: the stretch's words are aligned with the words of every line that overlaps it
      (by over half a second, or most: a word can be a line of its own, 0.4 s long);
      a word said but missing at the cut, or one word either side of it, fails when a
      reading with the fewest edits loses it there (``_lost_at``). A misheard word is one
      edit, a substitution, and passes; a word misheard and another lost beside it, or a
      word heard extra and another lost, are two edits, and the loss fails.
    - Doubled: a reading with the fewest edits hears a word of the stretch that was not
      said there, at the cut or one word either side of it (``_added_at``; in a run of one
      word said over and over, the extra copy anywhere in the run). The words that lines
      across two turns at the ends of the stretch carry from the turns beyond it cost
      nothing there, so a tie cannot slide one to the cut. Also doubled: a word of the
      stretch that the alignment holds but was not said there, or that the two lines at
      the cut hold more often than the stretch says it. Only those two lines are counted
      there: a line across two turns (2% of lines) carries words of a turn outside the
      stretch, and the fixture's turns share a small vocabulary, so counting it would flag
      words that were not doubled. The alignment also catches a doubled word the stretch
      says often."""
    before = [i for i, line in enumerate(lines) if line[0] < cut]
    after = [i for i, line in enumerate(lines) if line[0] >= cut]
    if not before or not after:
        return []  # ``jumps`` reports a cut with nothing after it; nothing before it is a
        # piece with no lines, whose turns ``turns_under_floor`` reports
    edge = (before[-1], after[0])
    ends = {owner[k] for k in edge} | {i for k in edge for i, t in enumerate(turns) if _overlap(lines[k], t) > 0.5}
    span = range(min(ends), max(ends) + 1)
    said = [w for i in span for w in _words(turns[i]["text"])]
    near = [k for k, line in enumerate(lines) if owner[k] in span or any(_overlap(line, turns[i]) > 0.5 for i in span)]
    heard = [w for k in near for w in _words(lines[k][2])]
    b = sum(len(_words(lines[k][2])) for k in near if lines[k][0] < cut)
    lost = _lost_at(said, heard, b)
    out = [[cut, "missing", list(dict.fromkeys(said[i] for i in lost))]] if lost else []
    free = _carried(near, edge, lines, turns, owner, span)
    doubled = {heard[j] for j in _added_at(said, heard, b, free) if heard[j] in said}
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, said, heard, autojunk=False).get_opcodes():
        if tag != "equal" and j1 - 1 <= b <= j2 + 1 and j2 - j1 > i2 - i1:
            doubled |= {w for w in heard[j1:j2] if w in said}
    extra = Counter(w for k in edge for w in _words(lines[k][2])) - Counter(said)
    doubled |= {w for w in extra if w in said}
    if doubled:
        out.append([cut, "doubled", sorted(doubled)])
    return out


def sat5_report(lines, manifest, cut_s, elapsed_s) -> dict:
    """SAT-5's checks over the stored lines ``[start, end, text, language]``, given the
    fixture's manifest of who spoke when and the pieces' cut points in seconds. Each
    list below must be empty:
    - ``over_15s``: lines longer than 15 seconds (ENG-3);
    - ``out_of_order``: a line that starts before the one before it;
    - ``outside``: a line that ends after the recording does;
    - ``jumps``: SAT-5's "without a jump at the piece boundaries". At each cut, the last line
      that starts before it must end by it (a piece's lines cannot run past its end), and
      the first line that starts after it must start where speech resumes, within
      ``AFTER_CUT_S`` of the next turn's start, or ``INSIDE_CUT_S`` of a cut inside a turn.
      A piece left on its own clock, or moved by a wrong amount, fails one or both;
    - ``at_cuts``: a word lost or doubled at a cut (``_at_cut``);
    - ``turns_under_floor``: turns with under ``COVERAGE_FLOOR`` of their words found in the
      lines that overlap them by over half a second or most, counting words as a multiset
      (a word said twice and found once is a word lost);
    - ``doubled``: turns whose lines hold over ``EXTRA_WORDS_MAX`` of the turn's words
      beyond its own count of them (a line stored twice).
    Reported, not checked: ``cross_turn`` (a line overlapping two turns by over half a
    second each; SPK-4 splits such lines by speaker), and the share of words found by
    language, so a long run's output is read, not only timed."""
    turns = manifest["turns"]
    starts = [line[0] for line in lines]
    over = [line[:3] for line in lines if line[1] - line[0] > 15.0 + 1e-6]
    order = [(a[:3], b[:3]) for a, b in zip(lines, lines[1:]) if b[0] < a[0] - 1e-6]
    outside = [line[:3] for line in lines if line[0] < 0 or line[1] > manifest["seconds"] + 1e-6]
    owner = [max(range(len(turns)), key=lambda i: _overlap(line, turns[i])) for line in lines]
    jumps, at_cuts = [], []
    for cut in cut_s:
        before = [line for line, s in zip(lines, starts) if s < cut]
        after = [line for line, s in zip(lines, starts) if s >= cut]
        if before and before[-1][1] > cut + 0.25:
            jumps.append([cut, f"a line of the piece before ends after the cut: {before[-1][:2]}"])
        inside = any(t["start_s"] < cut < t["end_s"] for t in turns)
        resumes = cut if inside else next((t["start_s"] for t in turns if t["start_s"] >= cut), None)
        early, late = INSIDE_CUT_S if inside else AFTER_CUT_S
        if resumes is not None and (not after or not early <= after[0][0] - resumes <= late):
            jumps.append([cut, f"speech resumes at {resumes}, the next line starts at {after[0][0] if after else None}"])
        at_cuts += _at_cut(cut, lines, turns, owner)
    cross, found = [], [Counter() for _ in turns]
    for line, own in zip(lines, owner):
        near = [i for i, t in enumerate(turns) if _overlap(line, t) > 0.5 or i == own]
        if len(near) > 1:
            cross.append(line[:3])
        for i in near:
            found[i] += Counter(_words(line[2]))
    said = [Counter(_words(t["text"])) for t in turns]
    shares = [sum(min(f[w], n) for w, n in s.items()) / max(sum(s.values()), 1) for f, s in zip(found, said)]
    extras = [{w: f[w] - n for w, n in s.items() if f[w] > n} for f, s in zip(found, said)]
    by_lang = {}
    for share, turn in zip(shares, turns):
        by_lang.setdefault(manifest["speakers"][int(turn["speaker"][1:]) - 1]["language"], []).append(share)
    return {"audio_s": manifest["seconds"], "elapsed_s": round(elapsed_s, 1), "pieces": len(cut_s) + 1,
            "lines": len(lines), "longest_line_s": round(max((l[1] - l[0] for l in lines), default=0), 2),
            "over_15s": over, "out_of_order": order, "outside": outside, "jumps": jumps, "at_cuts": at_cuts,
            "turns_under_floor": [[t["start_s"], round(s, 3)] for t, s in zip(turns, shares) if s < COVERAGE_FLOOR],
            "doubled": [[t["start_s"], e] for t, e in zip(turns, extras) if sum(e.values()) > EXTRA_WORDS_MAX],
            "cross_turn": cross, "lowest_turn_share": round(min(shares, default=1.0), 3),
            "word_share_by_language": {k: round(sum(v) / len(v), 3) for k, v in by_lang.items()},
            "turns_under_half": sum(1 for s in shares if s < 0.5), "turns": len(turns),
            "stored_lines": [line[:3] for line in lines]}
