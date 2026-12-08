"""The verdict of ``build/smoke_memory.py``: what makes its samples NFR-2's evidence (PKG-4, SAT-2).

A run passes only on complete evidence. Every ``working`` and ``after`` sample must
measure every live tracked process and each required role (``faults``); the budgets are
read from those samples only, as MiB (ruling C13-R): the sum at or under 1,024 while it
works and at or under 400 in the last ``after`` sample. The samples must also cover the
run: the last ``after`` sample's reading began at or past the end of the after period (a
reading that began before it and ended after it does not cover it), no two consecutive
``working`` or ``after`` samples, nor the last ``idle-before`` and the first ``working``
one, are more than twice the interval and a second apart (SAT-2 reads every 2 seconds; a slow reading would miss a peak between them; a
longer ``--interval`` widens the limit instead, and the result records both), and the
sampler ended on its own, neither failing (``Sampler.error``)
nor still running (``sampler_fault``). The result records the interval, that limit and the
fixture's length, so a pilot does not read like SAT-2.
"""
from __future__ import annotations

MIB = 1024 * 1024
WORKING_BUDGET_MIB = 1024  # NFR-2: at any moment while transcribing or labelling speakers
IDLE_BUDGET_MIB = 400      # NFR-2: five minutes after the last job
CORE_ROLES = ("app", "worker", "supervisor")


def _breakdown(sample: dict) -> dict:
    out: dict = {}
    for row in sample["processes"]:
        out[row["role"]] = round(out.get(row["role"], 0) + row["bytes"] / MIB, 1)
    return out


def faults(sample: dict, required: set[str]) -> list[str]:
    """Why ``sample`` is not complete evidence: a gap in the reading, a live tracked process
    with no reading, or a required role with no live, measured process."""
    found = [sample["gap"]] if sample.get("gap") else []
    unread = [f"{p['role']} {p['pid']}" for p in sample.get("unmeasured", []) if p["state"] != "exited"]
    if unread:
        found.append("no reading of the live " + ", ".join(unread))
    missing = sorted(required - {r["role"].split()[0] for r in sample["processes"]})
    if missing:
        found.append("no live, measured " + ", ".join(missing))
    return found


def sampler_fault(sampler) -> str | None:
    """Why the sampler's own run is not evidence: it failed (``error``), or it was still
    running when the verdict was read (its join timed out), so its samples may be cut short."""
    if sampler.error:
        return sampler.error
    if sampler.is_alive():
        return "the sampler was still running when the verdict was read (its join timed out)"
    return None


def verdict(sampler, *, app_mode: bool, speakers: bool, kept_audio: bool, view: dict,
            settle: float | None = None, after: float | None = None, interval: float = 2,
            fixture_s: float | None = None) -> dict:
    """The verdict on ``sampler``'s samples (a ``memory_sampler.Sampler``). Every ``working``
    and ``after`` sample must be complete (``faults``); the budgets are read from those
    samples only. Budgets and totals are MiB (ruling C13-R). The last after sample's
    reading must begin (``start_t``) ``after`` seconds or more past the after phase's start;
    consecutive working or after samples, and the last idle-before sample and the first
    working one, may be at most ``2 x interval + 1`` seconds apart (``interval``: the run's
    seconds between samples, SAT-2's 2 unless given), and each wider one is named; the
    sampler must have ended cleanly (``sampler`` in the result names a fault of its own).
    With ``kept_audio`` the recording's audio must have been kept: a failed keep ends the
    wait but is no completed conversion workload. ``fixture_s``, the fixture's length, is
    recorded."""
    fault, limit = sampler_fault(sampler), round(2 * interval + 1, 1)
    run = {"unit": "MiB", "settle_s": settle, "after_s": after, "interval_s": interval, "spacing_limit_s": limit,
           "fixture_s": fixture_s, "sampler": fault}
    by_phase = {p: [s for s in sampler.samples if s["phase"] == p] for p in ("idle-before", "working", "after")}
    if not all(by_phase.values()):
        return {"ok": False, "error": "a phase has no sample", "samples": {k: len(v) for k, v in by_phase.items()}, **run}
    deadline = round(sampler.entered["after"] + (after or 0), 1)
    required = set(CORE_ROLES) | ({"shell", "webkit"} if app_mode else set())
    measured = by_phase["working"] + by_phase["after"]
    incomplete = [{"t": s["t"], "phase": s["phase"], "faults": f} for s in measured if (f := faults(s, required))]
    spaced = [by_phase["idle-before"][-1], *measured]  # the switch into working is held to the limit too
    wide = [{"from_t": a["t"], "to_t": b["t"], "apart_s": round(b["t"] - a["t"], 1)}
            for a, b in zip(spaced, spaced[1:]) if round(b["t"] - a["t"], 1) > limit]
    peak = max(measured, key=lambda s: s["total_mib"])
    idle_before, last = by_phase["idle-before"][-1], by_phase["after"][-1]
    checks = {"peak_within_1024_mib": peak["total_mib"] <= WORKING_BUDGET_MIB,
              "after_within_400_mib": last["total_mib"] <= IDLE_BUDGET_MIB,
              "every_sample_complete": not incomplete,
              "samples_reach_the_after_deadline": last["start_t"] >= deadline,
              "samples_every_interval": not wide,
              "sampler_completed": fault is None,
              "speakers_labelled": (view["speakers_status"] == "ready") if speakers else True,
              "audio_kept": (view["audio"]["state"] == "kept") if kept_audio else True}
    return {"ok": all(checks.values()), "checks": checks, **run, "required_roles": sorted(required),
            "incomplete_samples": len(incomplete), "first_incomplete": incomplete[:20], "after_deadline_s": deadline,
            "wide_spacings": len(wide), "first_wide_spacings": wide[:20],
            "mode": "app" if app_mode else "core only (not SAT-2)", "speakers": speakers, "kept_audio": kept_audio,
            "idle_before": {"t": idle_before["t"], "total_mib": idle_before["total_mib"], "by_role": _breakdown(idle_before)},
            "peak": {"t": peak["t"], "total_mib": peak["total_mib"], "by_role": _breakdown(peak)},
            "after": {"t": last["t"], "total_mib": last["total_mib"], "by_role": _breakdown(last)},
            "recording": {"status": view["status"], "audio": view["audio"]["state"],
                          "summary": view["summary"]["status"], "speakers": view["speakers_status"]}}
