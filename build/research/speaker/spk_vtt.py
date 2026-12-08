#!/usr/bin/env python3
"""Turn the meeting platform's VTT transcript into a speaker reference with roles only.

Usage: spk_vtt.py MEETING.vtt OUT.json [--owner NAME] [--speaker-2 NAME]

The file is read by a child `cat` with a 20-second limit (the cloud folder it lives in
can hang). Each cue's voice tag is mapped to a role: the owner, speaker-2, and the rest
as tag-1, tag-2, ... in order of talk time. The output holds cue times and roles
only: no names and no text. Names given with --owner / --speaker-2 are matched as
case-insensitive substrings of the tag and are never written out.
"""
import argparse
import json
import os
import re
import subprocess
import sys

TIME = r"(\d+:)?(\d+):(\d+)[.,](\d+)"
CUE_RE = re.compile(TIME + r"\s*-->\s*" + TIME)
VOICE_RE = re.compile(r"<v(?:\.[^ >]*)?\s+([^>]+)>")


def seconds(h, m, s, frac):
    return int(h[:-1] if h else 0) * 3600 + int(m) * 60 + int(s) + int(frac) / 10 ** len(frac)


def read_with_limit(path, limit_s=20):
    proc = subprocess.Popen(["/bin/cat", path], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        out, err = proc.communicate(timeout=limit_s)
    except subprocess.TimeoutExpired:
        proc.kill()
        print(f"read timed out after {limit_s}s", flush=True)
        os._exit(3)  # do not wait on a child that may be stuck in the file system
    if proc.returncode != 0:
        sys.exit(f"read failed, rc={proc.returncode}: {err.decode(errors='replace').strip()}")
    return out.decode("utf-8", "replace")


def parse(text):
    cues, cur = [], None
    for line in text.splitlines():
        m = CUE_RE.search(line)
        if m:
            g = m.groups()
            cur = {"start": seconds(*g[0:4]), "end": seconds(*g[4:8]), "tag": None, "n_words": 0}
            cues.append(cur)
            continue
        if cur is None or not line.strip():
            continue
        v = VOICE_RE.search(line)
        body = VOICE_RE.sub("", line).replace("</v>", "")
        if v:
            cur["tag"] = v.group(1).strip()
        elif cur["tag"] is None and ":" in line[:40]:
            cur["tag"], body = line.split(":", 1)
            cur["tag"] = cur["tag"].strip()
        cur["n_words"] += len(body.split())
    return cues


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("vtt")
    ap.add_argument("out")
    ap.add_argument("--owner", default="")
    ap.add_argument("--speaker-2", default="")
    a = ap.parse_args()

    cues = parse(read_with_limit(a.vtt))
    talk = {}
    for c in cues:
        talk[c["tag"]] = talk.get(c["tag"], 0) + c["end"] - c["start"]
    roles, n = {}, 2
    for tag in sorted(talk, key=lambda t: -talk[t]):
        low = (tag or "").lower()
        if a.owner and a.owner.lower() in low:
            roles[tag] = "owner"
        elif a.speaker_2 and a.speaker_2.lower() in low:
            roles[tag] = "speaker-2"
        elif tag is None:
            roles[tag] = "untagged"
        else:
            roles[tag] = f"tag-{n - 1}"
            n += 1
    out = {"source": "meeting platform transcript (cue times and voice tags mapped to roles)",
           "segments": [{"start": c["start"], "end": c["end"], "speaker": roles[c["tag"]],
                         "n_words": c["n_words"]} for c in cues],
           "talk_min": {roles[t]: round(v / 60, 2) for t, v in talk.items()}}
    with open(a.out, "w") as f:
        json.dump(out, f, indent=0)
    print(json.dumps({"cues": len(cues), "talk_min": out["talk_min"]}))


if __name__ == "__main__":
    main()
