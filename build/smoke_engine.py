#!/usr/bin/env python3
"""SAT-4 run headless: the core transcribes the English-then-Spanish fixture (lane L05).

Starts the core's ``app`` role in a scratch home, imports the fixture through the
``ingest_paths`` command (plan 7.2 item 4: the old front end cannot, since L03), waits
for its recording to publish, and checks SAT-4's pass: the published text holds "rental
numbers" and "numeros de rentas" (accents and case ignored) and ``sessions.model`` names
the model file the core reports in ``health``. It also checks the header reads
"Language (auto-detected): unknown" (OD-3).

The model must already be installed where the core finds it (``health``'s model check
is ``ok``): this script installs nothing and opens no network connection. The home must
be new or empty, so the fixture cannot be taken for one already imported. Before it
writes anything, the final environment (``--home`` and ``--transcripts`` over the
caller's) passes ``build/run_scratch.py``'s checks, which also set ``HF_HUB_CACHE`` beside
the home when it is unset, and so does the work folder ``<home>-smoke-engine`` it writes
the fixture and the core's log into (PD-5, ruling Q5-R): for a frozen core at the
release version, the core's own guard is off.

    python3 build/smoke_engine.py --home <scratch home> --transcripts <scratch folder> \\
        [--core "<command that starts the core>"] [--fixture <WAV>] [--timeout 900]

``--core`` is split like a shell command and ``app`` is appended; by default this Python
runs ``-m escuchito_core`` from this checkout's ``core/``. B1 passes the packaged core.
Prints JSON lines. Exit 0: SAT-4 passes; 1: a check failed; 2: it could not run (the
import of the fixture failing included).
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time
import unicodedata
import wave
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
STORE = "escuchito.sqlite3"
PHRASES = ("rental numbers", "numeros de rentas")
# The fixture: one English then one Spanish sentence, each at the start of a turn slot of
# TURN_S seconds as build/fixtures/say_fixture.py lays turns out (speech, then silence).
# Synthetic speech; no name, no real recording.
TURNS = (("Samantha", "en", "Please send me the rental numbers for last month before Friday."),
         ("Paulina", "es", "Por favor, mándame los números de rentas del mes pasado antes del viernes."))
TURN_S = 10.0
RATE = 16000


def fold(text: str) -> str:
    """Lower case, accents dropped: SAT-4 ignores accents."""
    return "".join(c for c in unicodedata.normalize("NFKD", text.lower()) if not unicodedata.combining(c))


def make_fixture(out_wav: Path) -> dict:
    """Write the fixture with L01's synthesiser (``say``, its voice and format checks) and
    return its manifest. Raises ValueError when a voice is missing or a turn overruns. Each
    turn is synthesised in a folder of this call's own, removed after, so a reused work
    folder or another run's files are never overwritten or removed."""
    sys.path.insert(0, str(REPO / "build" / "fixtures"))
    from say_fixture import SaySynth, Speaker, _check  # noqa: PLC0415 - L01's module

    synth = SaySynth()
    _check([Speaker(v, lang) for v, lang, _ in TURNS], TURN_S * len(TURNS), TURN_S, synth.voices())
    slot, turns = int(TURN_S * RATE), []
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(out_wav), "wb") as out, tempfile.TemporaryDirectory(prefix="smoke-engine-") as own:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(RATE)
        for n, (voice, language, text) in enumerate(TURNS):
            part = Path(own) / f"turn-{n}.wav"
            synth.speak(voice, text, part)
            with wave.open(str(part), "rb") as w:
                pcm = w.readframes(w.getnframes())
            if len(pcm) // 2 > slot:
                raise ValueError(f"turn {n + 1} runs past its {TURN_S:g} s slot")
            out.writeframes(pcm + bytes(2 * slot - len(pcm)))
            turns.append({"language": language, "start_s": n * TURN_S, "end_s": n * TURN_S + len(pcm) / 2 / RATE})
    return {"seconds": TURN_S * len(TURNS), "turns": turns}


def model_file(detail: str) -> str:
    """The model file's name without its extension, from ``health``'s model detail,
    ``<path> (<where>)``: the path is what comes before the last " (", so the wording of
    ``<where>`` cannot change the name."""
    return Path(detail.rsplit(" (", 1)[0]).stem


def ended_command(client, command_id):
    """The command's result once it has ended (``done_at`` set), else None."""
    result = client.call("command.result", {"id": command_id})
    return result if result.get("done_at") else None


def wait_until(fn, timeout: float, label: str):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = fn()
        if value:
            return value
        time.sleep(0.5)
    raise TimeoutError(f"timed out after {timeout:g} s waiting for {label}")


def emit(**fields) -> None:
    print(json.dumps(fields, ensure_ascii=False), flush=True)


def published(home: Path):
    store = home / STORE
    if not store.exists():
        return None
    with sqlite3.connect(store.as_uri() + "?mode=ro", uri=True) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT id, transcript_path, model FROM sessions WHERE status='published' "
                           "ORDER BY id LIMIT 1").fetchone()
        return dict(row) if row else None


def run(args) -> int:
    sys.path[:0] = [str(REPO / "build"), str(REPO / "core")]
    import run_scratch  # noqa: PLC0415 - build/run_scratch.py, PD-5's outer layer
    from escuchito_core.rpc.client import RpcClient  # noqa: PLC0415 - from this checkout

    try:  # the options replace what the caller's environment holds, so they are checked here (Q5-R)
        env = run_scratch.scratch_env({**os.environ, "ESCUCHITO_HOME": str(args.home),
                                       "ESCUCHITO_TRANSCRIPTS_DIR": str(args.transcripts)})
        home = Path(env["ESCUCHITO_HOME"])
        work = Path(run_scratch.checked_output("the work folder", str(home.parent / f"{home.name}-smoke-engine")))
    except run_scratch.Refused as exc:
        emit(ok=False, error=f"refused: {exc}")
        return 2
    if home.exists() and any(home.iterdir()):
        emit(ok=False, error=f"--home must be new or empty: {home}")
        return 2
    # The core runs from core/, so a relative --fixture is resolved against the caller's folder.
    fixture = args.fixture.resolve() if args.fixture else work / "sat4-en-es.wav"
    if args.fixture is None:
        try:
            emit(fixture=str(fixture), **make_fixture(fixture))
        except ValueError as error:
            emit(ok=False, error=f"cannot make the fixture: {error}")
            return 2
    home.mkdir(parents=True, exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)
    (home / "settings.json").write_text(json.dumps({
        "consent_accepted": True, "onboarding_complete": True, "source": "mic", "standby_enabled": False}))
    core = shlex.split(args.core) if args.core else [sys.executable, "-m", "escuchito_core"]
    with (work / "core.log").open("w") as log:
        proc = subprocess.Popen([*core, "app"], cwd=str(REPO / "core"), env=env, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=log)
        client = RpcClient.over_process(proc)
        try:
            emit(ping=client.call("ping"))
            checks = {c["id"]: c for c in client.call("health")["checks"]}
            model = checks.get("model", {})
            emit(model_check=model)
            if model.get("status") != "ok":
                emit(ok=False, error="the speech model is not installed where the core looks")
                return 2
            command = client.call("command", {"kind": "ingest_paths", "payload": {"paths": [str(fixture)]}})
            ended = wait_until(lambda: ended_command(client, command["command_id"]), 120, "the ingest command")
            emit(ingested_at=ended["done_at"])
            if str(ended.get("result") or "").startswith("error:"):  # a failed ingest sets done_at too
                emit(ok=False, error=f"the import failed: {ended['result']}", core_log=str(work / "core.log"))
                return 2
            started = time.monotonic()
            row = wait_until(lambda: published(home), args.timeout, "a published recording")
            text = Path(row["transcript_path"]).read_text(encoding="utf-8")
            found = {p: p in fold(text) for p in PHRASES}
            expected_model = model_file(model["detail"])
            header_ok = "- Language (auto-detected): unknown" in text
            ok = all(found.values()) and row["model"] == expected_model and header_ok
            emit(ok=ok, phrases=found, sessions_model=row["model"], model_file=expected_model,
                 language_unknown=header_ok, publish_wait_s=round(time.monotonic() - started, 1),
                 transcript=row["transcript_path"])
            return 0 if ok else 1
        except (TimeoutError, RuntimeError) as error:
            emit(ok=False, error=str(error), core_log=str(work / "core.log"))
            return 1
        finally:
            try:
                client.call("shutdown", timeout=30)
            except Exception:  # noqa: BLE001 - the core may already be gone
                pass
            client.close()
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.terminate()
                proc.wait(timeout=10)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--home", type=Path, required=True, help="a new or empty scratch home")
    parser.add_argument("--transcripts", type=Path, required=True, help="a scratch export folder, beside the home")
    parser.add_argument("--core", help="the command that starts the core (default: this Python -m escuchito_core)")
    parser.add_argument("--fixture", type=Path, help="a 16 kHz mono WAV to import (default: make SAT-4's)")
    parser.add_argument("--timeout", type=float, default=900, help="seconds to wait for the publish")
    return run(parser.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
