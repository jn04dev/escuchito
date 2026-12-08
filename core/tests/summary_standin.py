"""A stand-in for the summary helper (``escuchito-summarize``), for lane L08's tests.

``make(folder)`` writes an executable script that answers as ``build/summarize.swift``
does: one JSON object on stdout, and on a failure exit 1 with ``error`` and ``kind``
(``filtered``, ``unavailable`` or ``failed``). It never calls a model.

The script finds the piece tags (``PIECE<n>``) in the text it is sent and looks up a
rule for the first tag it has one for, or ``merge`` for a merging call (text starting
with ``review.MERGE_PROMPT``), else ``*``, else ``ok``. The rules are a JSON file the
test rewrites between attempts (``Standin.rules``), so one transcript can be filtered
on one attempt and summarised on the next. Rules: ``ok``, ``filter``, ``refuse``,
``fail``, ``hang`` (sleeps, with a child process holding stdout, until killed), ``off``
(the model is unavailable), ``crash`` (exit 3, no output), ``garble`` (not JSON) and
``blank`` (an empty summary). A successful answer's summary names the tags it was sent,
so a merged summary shows which pieces reached it.

Each call appends a JSON line to the log (``Standin.calls()``): its tags, whether it was
a merge, the language, the rule and its process id.
"""
from __future__ import annotations

import json
import stat
import sys
from pathlib import Path

SCRIPT = r'''#!{python}
import json, os, re, subprocess, sys, time
LOG, RULES = {log!r}, {rules!r}
request = json.loads(sys.stdin.read())
text = request["text"]
merge = text.startswith({merge!r})
tags = sorted(set(re.findall(r"PIECE\d+", text)), key=lambda t: int(t[5:]))
rules = json.loads(open(RULES).read()) if os.path.exists(RULES) else {{}}
rule = rules.get("merge") if merge else next((rules[t] for t in tags if t in rules), None)
rule = rule or rules.get("*") or "ok"
with open(LOG, "a") as log:
    log.write(json.dumps({{"tags": tags, "merge": merge, "language": request["language"],
                          "rule": rule, "pid": os.getpid()}}) + "\n")
def fail(kind, error, **extra):
    print(json.dumps(dict(error=error, kind=kind, **extra)))
    sys.exit(1)
if rule == "filter":
    fail("filtered", "guardrailViolation: the content was blocked")
if rule == "refuse":
    fail("filtered", "refusal: the model declined")
if rule == "fail":
    fail("failed", "rateLimited")
if rule == "off":
    fail("unavailable", "On-device Apple Intelligence is unavailable.", reason="appleIntelligenceNotEnabled")
if rule == "crash":
    sys.exit(3)
if rule == "garble":
    print("not json")
    sys.exit(0)
if rule == "hang":
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    with open(LOG, "a") as log:
        log.write(json.dumps({{"child": child.pid}}) + "\n")
    time.sleep(60)
names = "+".join(tags) or "none"
print(json.dumps({{"title": "Title " + names, "summary": "" if rule == "blank" else "Summary " + names,
                  "topics": ["Topic " + names], "participants": []}}))
'''


class Standin:
    def __init__(self, folder: Path):
        from escuchito_core import review
        self.path = Path(folder) / "escuchito-summarize"
        self.log = Path(folder) / "calls.jsonl"
        self.rules_file = Path(folder) / "rules.json"
        self.path.write_text(SCRIPT.format(python=sys.executable, log=str(self.log),
                                           rules=str(self.rules_file),
                                           merge=review.MERGE_PROMPT), encoding="utf-8")
        self.path.chmod(self.path.stat().st_mode | stat.S_IXUSR)

    def rules(self, **rules):
        """Set the rules for the next calls, by tag (``PIECE2="filter"``), ``merge`` or
        ``star`` (the default for an untagged or unruled piece)."""
        data = {("*" if key == "star" else key): value for key, value in rules.items()}
        self.rules_file.write_text(json.dumps(data), encoding="utf-8")

    def calls(self) -> list:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()
                if '"tags"' in line]

    def children(self) -> list:
        if not self.log.exists():
            return []
        return [json.loads(line)["child"] for line in self.log.read_text(encoding="utf-8").splitlines()
                if '"child"' in line]

    def piece_calls(self, tag: str) -> int:
        """How many non-merge calls were sent a piece carrying ``tag``."""
        return sum(1 for call in self.calls() if not call["merge"] and tag in call["tags"])


def transcript(*tags: str, lines_per_piece: int = 49) -> str:
    """A synthetic transcript of one block per tag, each about one piece long (about
    4,370 characters; ``review.analyze`` cuts near every 4,500 with a 150 overlap, so
    pieces start about 4,345 apart), with the tag in the block's middle line only, so
    each tag lands in exactly one piece. No real speech or names."""
    blocks = []
    for tag in tags:
        lines = [f"[0:00:{n % 60:02d} - 0:00:{(n + 1) % 60:02d}] " + "a synthetic line about the garden " * 2
                 for n in range(lines_per_piece)]
        lines[lines_per_piece // 2] = f"[0:00:30 - 0:00:31] the {tag} part of the synthetic talk " + "x" * 40
        blocks.append("\n".join(lines))
    return "\n".join(blocks)
