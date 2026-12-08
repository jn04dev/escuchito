#!/usr/bin/env python3
"""Print what transcribe.cpp says a model can do: capabilities and feature flags.

Usage: caps.py MODEL.gguf [MODEL.gguf ...]
Loads each model (no audio is run) and prints one JSON object per model on stdout.
"""
import json
import sys
import time

import transcribe_cpp as t

FEATURES = ["initial_prompt", "temperature_fallback", "long_form", "cancellation", "pnc",
            "itn", "diarization", "vocabulary", "context_prompt", "instruct",
            "transcript_prefix"]

for path in sys.argv[1:]:
    t0 = time.monotonic()
    m = t.Model(path)
    load_s = time.monotonic() - t0
    out = {"model": path.rsplit("/", 1)[-1], "arch": m.arch, "variant": m.variant,
           "backend": m.backend, "load_s": round(load_s, 2),
           "roles": sorted(r.name for r in m.roles)}
    if t.Role.ASR in m.roles:
        caps = m.capabilities
        out["capabilities"] = {k: getattr(caps, k) for k in caps.__dataclass_fields__}
        out["capabilities"]["languages"] = len(caps.languages)
        out["has_en_es"] = [code in caps.languages for code in ("en", "es")]
        out["supports"] = {f: m.supports(f) for f in FEATURES}
        out["accepts_WhisperRunOptions"] = m.accepts(t.WhisperRunOptions())
        s = m.session()
        out["session_limits"] = {k: getattr(s.limits, k) for k in s.limits.__dataclass_fields__}
    if t.Role.LANGID in m.roles:
        info = m.langid_info
        out["langid_info"] = {k: getattr(info, k) for k in info.__dataclass_fields__}
    print(json.dumps(out), flush=True)
    m.close()
