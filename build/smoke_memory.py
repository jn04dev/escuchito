#!/usr/bin/env python3
"""Enforce NFR-2's memory budgets on a packaged build (PKG-4, SAT-2; plan 7.2 item 5, 7.3).

It starts the app in a scratch home, imports a long fixture through the core's
``ingest_paths`` command, and samples ``/usr/bin/footprint`` of every process NFR-2 names
every 2 seconds: the shell, its WebKit helper processes, the core's app, worker and
supervisor roles, the resource tracker, and the summary helper and the converter while
they run (every descendant of the shell a sample finds is counted, and one a sample has
found stays counted until it exits, even once re-parented to PID 1; one that starts and is
re-parented between two samples is never seen; a WebKit helper is a launchd child, so it
is matched by name, by the process that macOS holds responsible for it, and by being new
since the launch). The sum must stay at or under 1,024 MiB while it works and be at or
under 400 MiB ``--after`` seconds (default 300) after the last job ends. Every working and
after sample must measure every live tracked process and each required role (``app``,
``worker``, ``supervisor``; ``shell`` and ``webkit`` with ``--app``): a failed reading or
a lost process fails the run, never passes it on a smaller sum. So does the sampler's own
failure (an error, or still running when the verdict is read), samples that stop before
the after period ends (the sampler takes a last reading, begun once stopped; a reading
begun before the end does not cover it; and each ``footprint`` and ``ps`` call has a time
limit, so a hung one is a gap), and two consecutive working or after samples, or the last
idle-before and the first working one, more than twice ``--interval`` and a second apart.

* ``--app Escuchito.app`` runs the shell's executable directly, so the environment
  reaches it (``open`` passes none), and talks to the core through a ``--client`` core.
* ``--core <escuchito-core>`` runs the frozen core's ``app`` role alone: a reading of
  the core's processes on a Mac without a shell build, not SAT-2.

The last job has ended when the recording is published, its audio is no longer pending
(AUD-2's converter; ``--no-kept-audio`` only for a core without L09's keep step, which no
build from ``main`` is), its summary has settled (not ``pending`` or ``analyzing``), and,
with ``--speakers``, its speakers have settled (``ready``, ``failed`` or ``no_audio``; a
run with speakers requires ``ready``). A failed keep ends the wait too, but a run with
kept audio requires ``kept``, so a conversion that did not complete never passes. The home
is new, empty, or holds only ``models/`` with catalogue model folders (the speech model's
only, without ``--speakers``), and the final environment passes ``build/run_scratch.py``'s
checks before anything starts (``build/memory_home.py``), as do ``--out`` and
``--fixture-out``, the places it writes: neither may be, lie under or (an existing folder)
hold a link into a protected home, an export folder, V1's home or the real model cache,
nor be or hold a file with a second name (a hard link), which the run would overwrite. The
speech model must be where the core looks (``health``), for example through
``HF_HUB_CACHE`` from ``build/run_scratch.py``.

Every sample (``build/memory_sampler.py``) goes to ``<out>/samples.jsonl`` and the verdict
(``build/memory_verdict.py``) to ``<out>/result.json``, with the interval and the
fixture's length, read from the WAV, so a pilot does not read like SAT-2.
Make the 180-minute fixture once with ``--minutes 180 --fixture-out <wav>``, which needs
no ``--app`` or ``--core``; run the five-minute one first and read its output (plan 5.3).

    python3 build/smoke_memory.py (--app <Escuchito.app> | --core <escuchito-core>)
        [--home H] [--transcripts T] [--fixture WAV | --minutes N] [--speakers] [--out DIR]
    python3 build/smoke_memory.py --fixture-out <wav> [--minutes N] [--speaker VOICE:LANG ...]

Exit 0: within budget; 1: over budget or a check failed; 2: it could not run.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import plistlib
import sqlite3
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "build"))
from memory_sampler import JOIN_S, Sampler, process_table  # noqa: E402 - build/memory_sampler.py
from memory_verdict import verdict  # noqa: E402 - build/memory_verdict.py
UNSETTLED_SUMMARY = (None, "pending", "analyzing")
SETTLED_SPEAKERS = ("ready", "failed", "no_audio")
DEFAULT_SPEAKERS = ("Samantha:en", "Daniel:en", "Paulina:es")


def emit(**fields) -> None:
    print(json.dumps(fields, ensure_ascii=False), flush=True)


def _make_fixture(path: Path, minutes: float, speakers: list[str]) -> dict:
    sys.path.insert(0, str(REPO / "build" / "fixtures"))
    from say_fixture import Speaker, make_fixture  # noqa: PLC0415 - L01's module

    voices = [Speaker(*s.split(":", 1)) for s in speakers]
    manifest = make_fixture(path, voices, minutes * 60, 20.0, seed=7)
    return {"seconds": minutes * 60, "turns": len(manifest["turns"]), "speakers": speakers}


def _fixture_seconds(path: Path) -> float | None:
    """The fixture's length, from its WAV header; ``None`` when it cannot be read as one."""
    try:
        with wave.open(str(path), "rb") as audio:
            return round(audio.getnframes() / audio.getframerate(), 1)
    except (OSError, EOFError, RuntimeError, wave.Error, ZeroDivisionError):  # 3.12: a chunk past the RIFF end
        return None


def _interval(text: str) -> float:
    """``--interval``: a finite number of seconds above 0. ``nan`` would turn the spacing
    check off, and ``inf``, 0 or less are no sampling interval."""
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number of seconds: {text!r}") from None
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError(f"must be a finite number of seconds above 0, not {text!r}")
    return value


def _published(home: Path):
    store = home / "escuchito.sqlite3"
    if not store.exists():
        return None
    with sqlite3.connect(store.as_uri() + "?mode=ro", uri=True) as conn:
        row = conn.execute("SELECT id FROM sessions WHERE status='published' ORDER BY id LIMIT 1").fetchone()
    return row[0] if row else None


def _settled(view: dict, speakers: bool, kept_audio: bool) -> bool:
    return (view["status"] == "published" and (not kept_audio or view["audio"]["state"] != "pending")
            and view["summary"]["status"] not in UNSETTLED_SUMMARY
            and (not speakers or view["speakers_status"] in SETTLED_SPEAKERS))


def run(args) -> int:
    sys.path[:0] = [str(REPO / "build"), str(REPO / "core")]
    import memory_home  # noqa: PLC0415 - build/memory_home.py: where a run may start
    import run_scratch  # noqa: PLC0415 - build/run_scratch.py: the places it may write
    from escuchito_core.rpc.client import RpcClient  # noqa: PLC0415 - from this checkout

    try:
        env = memory_home.checked(os.environ, home=args.home, transcripts=args.transcripts, speakers=args.speakers)
        out = Path(run_scratch.checked_output("--out", args.out)) if args.out else None
    except run_scratch.Refused as exc:
        emit(ok=False, error=f"refused: {exc}")
        return 2
    home = Path(env["ESCUCHITO_HOME"])
    if out is None:  # beside the checked home, whose folder a new home may not have yet
        home.parent.mkdir(parents=True, exist_ok=True)
        out = Path(tempfile.mkdtemp(prefix="smoke-memory-", dir=str(home.parent)))
    out.mkdir(parents=True, exist_ok=True)
    fixture = args.fixture or out / f"fixture-{args.minutes:g}min.wav"
    if args.fixture is None:
        emit(fixture=str(fixture), **_make_fixture(fixture, args.minutes, args.speaker or list(DEFAULT_SPEAKERS)))
    home.mkdir(parents=True, exist_ok=True)
    (home / "settings.json").write_text(json.dumps({"consent_accepted": True, "onboarding_complete": True,
                                                    "source": "mic", "standby_enabled": False}))

    app_mode = args.app is not None
    if app_mode:
        app = Path(args.app)
        exe = app / "Contents" / "MacOS" / plistlib.loads((app / "Contents" / "Info.plist").read_bytes())["CFBundleExecutable"]
        core = app / "Contents" / "Resources" / "core" / "escuchito-core"
    else:
        exe = core = Path(args.core)
    before = set(process_table())
    log = (out / "app.log").open("w")
    if app_mode:
        top = subprocess.Popen([str(exe)], env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        time.sleep(5)  # the shell starts the core, which makes the home and the store
        rpc = subprocess.Popen([str(core), "app", "--client"], env=env, stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=log)
    else:
        top = rpc = subprocess.Popen([str(core), "app"], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log)
    client = RpcClient.over_process(rpc)
    sampler = Sampler(top.pid, before, app_mode, out, args.interval)
    try:
        emit(ping=client.call("ping"), out=str(out))
        model = {c["id"]: c for c in client.call("health")["checks"]}.get("model", {})
        if model.get("status") != "ok":
            emit(ok=False, error="the speech model is not installed where the core looks", model_check=model)
            return 2
        sampler.start()
        time.sleep(args.settle)
        sampler.phase = "working"
        command = client.call("command", {"kind": "ingest_paths", "payload": {"paths": [str(fixture)]}})
        emit(ingest=command, at_s=round(time.monotonic() - sampler.start_s, 1))
        deadline, view = time.monotonic() + args.timeout, None
        while time.monotonic() < deadline:
            ident = _published(home)
            view = client.call("library.recording", {"id": ident}) if ident else None
            if view and _settled(view, args.speakers, args.kept_audio):
                break
            time.sleep(2)
        else:
            emit(ok=False, error=f"the jobs did not end within {args.timeout:g} s", recording=view and {
                "status": view["status"], "audio": view["audio"]["state"], "summary": view["summary"]["status"],
                "speakers": view["speakers_status"]})
            return 1
        sampler.phase = "after"
        emit(last_job_ended_at_s=round(time.monotonic() - sampler.start_s, 1))
        time.sleep(args.after)
        sampler.stop.set()
        sampler.join(JOIN_S)  # the last reading; a sampler still running then fails the verdict
        result = verdict(sampler, app_mode=app_mode, speakers=args.speakers, kept_audio=args.kept_audio, view=view,
                         settle=args.settle, after=args.after, interval=args.interval,
                         fixture_s=_fixture_seconds(fixture))
        (out / "result.json").write_text(json.dumps(result, indent=2) + "\n")
        emit(**result)
        return 0 if result["ok"] else 1
    finally:
        sampler.stop.set()
        if not app_mode:
            try:
                client.call("shutdown", timeout=30)
            except Exception:  # noqa: BLE001 - the core may already be gone
                pass
        client.close()
        for proc in dict.fromkeys((rpc, top)):
            try:
                if app_mode and proc is top:
                    proc.terminate()
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.terminate()
                proc.wait(timeout=10)
        log.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    target = parser.add_mutually_exclusive_group()  # one is required for a run, none for --fixture-out
    target.add_argument("--app", help="the packaged Escuchito.app (SAT-2)")
    target.add_argument("--core", help="a frozen core's escuchito-core, alone (a reading, not SAT-2)")
    parser.add_argument("--home", help="a scratch home, new, empty or holding only models/ (default: $ESCUCHITO_HOME)")
    parser.add_argument("--transcripts", help="a scratch export folder (default: $ESCUCHITO_TRANSCRIPTS_DIR)")
    parser.add_argument("--fixture", type=Path, help="a 16 kHz mono WAV to import (default: make one)")
    parser.add_argument("--fixture-out", type=Path, help="make the fixture here and stop")
    parser.add_argument("--minutes", type=float, default=180, help="the fixture to make, in minutes")
    parser.add_argument("--speaker", action="append", help=f"VOICE:LANG for the fixture (default {', '.join(DEFAULT_SPEAKERS)})")
    parser.add_argument("--speakers", action="store_true", help="speaker labelling runs and must end ready")
    parser.add_argument("--kept-audio", action=argparse.BooleanOptionalAction, default=True,
                        help="wait for the audio to be kept and require it (--no-kept-audio only for a core "
                             "without L09's keep step, which no build from main is)")
    parser.add_argument("--settle", type=float, default=60, help="seconds of idle sampling before the import")
    parser.add_argument("--after", type=float, default=300, help="seconds to sample after the last job")
    parser.add_argument("--interval", type=_interval, default=2, help="seconds between samples")
    parser.add_argument("--timeout", type=float, default=4 * 3600, help="seconds to wait for the last job")
    parser.add_argument("--out", help="the evidence folder (default: a new folder beside the home)")
    args = parser.parse_args(argv)
    if not args.fixture_out and args.app is None and args.core is None:
        parser.error("one of the arguments --app --core is required (or --fixture-out, to make the fixture only)")
    if args.fixture_out:
        import run_scratch  # noqa: PLC0415 - build/run_scratch.py: the places it may write
        try:  # the writer (say_fixture._reserve) stages to a new .say_fixture-<hex>.partial (O_EXCL), then renames
            target = Path(run_scratch.checked_output("--fixture-out", str(args.fixture_out), risk=run_scratch.REPLACED))
        except run_scratch.Refused as exc:
            emit(ok=False, error=f"refused: {exc}")
            return 2
        emit(fixture=str(target), **_make_fixture(target, args.minutes, args.speaker or list(DEFAULT_SPEAKERS)))
        return 0
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
