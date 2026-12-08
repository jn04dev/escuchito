#!/usr/bin/env python3
"""End-to-end smoke of the core the desktop app runs, against the 1.0.0 contract.

All state is under a fresh temporary folder, never the real home, and the environment
passes ``build/run_scratch.py``'s checks before the core starts, which set ``HF_HUB_CACHE``
beside the home when it is unset (exit 2 on a refusal). ``say -o`` makes the speech, so
no microphone opens and nothing plays. The default core is this checkout's
source; ``--core`` takes a frozen build's executable (or an argv prefix). The speech model
must already be where the core finds it (``health``'s model check): through
``build/run_scratch.py``, ``HF_HUB_CACHE`` names a scratch copy of the model cache.

It checks: settings round-trip and refusals; an imported file is transcribed and
published into the app's library, not the export folder; the source file is unchanged;
rename, delete and restore; the summary settles (it waits for any state but ``pending``
and ``analyzing`` and prints it; ``ready`` is required unless ``--summary any``); every
removal of REM-1 and the L03 card is gone (a removed method answers method-not-found,
-32601; a removed review action or settings key gets the core's own unknown-action or
unknown-key refusal on an otherwise valid request; any other error does not count); a
``--client`` core answers; a second app instance is refused; settings and the title
survive a restart.

    python3 build/smoke_app.py [--core <escuchito-core>] [--summary required|any] [--keep]

Every check runs under ``python -O`` too (none is an ``assert``).

Exit 0: every check passed; 1: a check failed; 2: it could not run (no model).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
UNSETTLED = (None, "pending", "analyzing")
# REM-1's removals, and those the L03 card adds (summary.*, transcripts.list and
# transcripts.preview, retain_audio): none may remain in the packaged core.
REMOVED_METHODS = ("jev.connect", "jev.disconnect", "jev.test", "summary.download", "summary.status",
                   "transcripts.decisions", "transcripts.export_decisions", "transcripts.list", "transcripts.preview")
REMOVED_ACTIONS = ("decision", "categories", "categories_auto", "retry_jev", "reviewed", "send", "edit")
# Each removed key with a value 0.2.10 accepted, so that only the key itself can be refused.
REMOVED_KEYS = {"taxonomy": {}, "jev_enabled": False, "jev_key_source": "app", "jev_key_account": "default",
                "naming_prompt": True, "retain_audio": False}


class CheckFailed(Exception):
    """A check of the smoke failed; the run exits 1."""


def check(condition, detail) -> None:
    """A check that runs under ``python -O`` too, where Python drops every ``assert``."""
    if not condition:
        raise CheckFailed(detail if isinstance(detail, str) else repr(detail))


def wait_until(fn, timeout, label):
    end = time.monotonic() + timeout
    last = None
    while time.monotonic() < end:
        last = fn()
        if last:
            return last
        time.sleep(0.25)
    raise RuntimeError(f"timed out waiting for {label}: {last!r}")


def published_id(state: Path):
    store = state / "escuchito.sqlite3"
    if not store.exists():
        return None
    with sqlite3.connect(store.as_uri() + "?mode=ro", uri=True) as conn:
        row = conn.execute("SELECT id FROM sessions WHERE status='published' ORDER BY id LIMIT 1").fetchone()
    return row[0] if row else None


def refused(call, method: str, params, *, message: str | None = None) -> bool:
    """True only for the refusal named: with no ``message``, method-not-found (-32601);
    with one, a handler's refusal (-32603) whose message holds it. Any other error (a
    method that is there and fails inside, or refuses its parameters) is not a refusal."""
    from escuchito_core.rpc.protocol import ERROR_INTERNAL, ERROR_METHOD_NOT_FOUND, RpcError
    try:
        call(method, params)
    except RpcError as exc:
        if message is None:
            return exc.code == ERROR_METHOD_NOT_FOUND
        return exc.code == ERROR_INTERNAL and message in exc.message
    return False


def removal_failures(call, ident: int) -> list[str]:
    """Every removal the core still serves, asked on otherwise valid requests (``ident`` is
    a live recording): each method must be unknown, each action and key refused as unknown."""
    failures = [f"{method} is not method-not-found" for method in REMOVED_METHODS
                if not refused(call, method, {"id": ident})]
    failures += [f"review action {action} is not refused as unknown" for action in REMOVED_ACTIONS
                 if not refused(call, "transcripts.review", {"id": ident, "action": action}, message="unknown review action")]
    failures += [f"settings key {key} is not refused as unknown" for key, value in REMOVED_KEYS.items()
                 if not refused(call, "settings.set", {"values": {key: value}}, message=f"unknown setting(s): {key}")]
    return failures


def text_of(view: dict) -> str:
    return " ".join(row.get("text", "") for row in view["rows"]).lower()


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--core", default="", help="core executable or argv prefix")
    ap.add_argument("--timeout", type=float, default=180.0)
    ap.add_argument("--summary", choices=("required", "any"), default="required",
                    help="'any': accept any settled summary state (a core without the helper)")
    ap.add_argument("--keep", action="store_true", help="keep the isolated smoke directory")
    ns = ap.parse_args(argv)
    root = Path(tempfile.mkdtemp(prefix="escuchito-smoke-", dir="/private/tmp"))
    state, output, source = root / "state", root / "output", root / "source"
    state.mkdir(); output.mkdir(); source.mkdir()
    (state / "settings.json").write_text(json.dumps({"source": "mic", "standby_enabled": False}))
    sys.path.insert(0, str(REPO / "build"))
    import run_scratch  # noqa: PLC0415 - build/run_scratch.py, PD-5's outer layer
    try:  # HF_HUB_CACHE checked, or set beside the home: never the real shared cache
        env = run_scratch.scratch_env({**os.environ, "ESCUCHITO_HOME": str(state), "ESCUCHITO_TRANSCRIPTS_DIR": str(output)})
    except run_scratch.Refused as exc:
        print(json.dumps({"ok": False, "error": f"refused: {exc}"}))
        if not ns.keep:
            shutil.rmtree(root, ignore_errors=True)
        return 2
    env["PYTHONPATH"] = str(REPO / "core") + os.pathsep + env.get("PYTHONPATH", "")
    sys.path.insert(0, str(REPO / "core"))
    app_argv = (shlex.split(ns.core) if ns.core else [sys.executable, "-m", "escuchito_core"]) + ["app"]

    aiff = source / "smoke.aiff"
    audio = source / "smoke.wav"
    subprocess.run(["say", "-o", str(aiff), "Escuchito smoke test. The quick brown fox jumps over the lazy dog."], check=True)
    subprocess.run(["afconvert", "-f", "WAVE", "-d", "LEI16@16000", str(aiff), str(audio)], check=True)
    original_hash = hashlib.sha256(audio.read_bytes()).hexdigest()
    proc = subprocess.Popen(app_argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    from escuchito_core.rpc.client import RpcClient
    client = RpcClient.over_process(proc)
    status = 1
    try:
        check(client.call("ping")["ok"] is True, "ping did not answer ok")
        model = {c["id"]: c for c in client.call("health")["checks"]}.get("model", {})
        if model.get("status") != "ok":
            print(json.dumps({"ok": False, "error": "the speech model is not installed where the core looks",
                              "model_check": model}))
            status = 2
            return status
        check(refused(client.call, "command", {"kind": "does_not_exist", "payload": None},
                      message="unknown command kind"), "unknown command accepted")
        client.call("settings.set", {"values": {"consent_accepted": True, "onboarding_complete": True, "transcripts_dir": str(output)}})
        settings = client.call("settings.get")
        check(settings.get("transcripts_dir") == str(output), "the export folder did not round-trip")
        check("taxonomy" not in settings and "jev_enabled" not in settings, sorted(settings))
        command = client.call("command", {"kind": "ingest_paths", "payload": {"paths": [str(audio)]}})
        wait_until(lambda: client.call("command.result", {"id": command["command_id"]}).get("done_at"), ns.timeout, "ingest command")
        ident = wait_until(lambda: published_id(state), ns.timeout, "published transcript")
        view = client.call("library.recording", {"id": ident})
        transcript = Path(view["transcript_path"])
        check(transcript.is_file() and state in transcript.parents, transcript)
        check(transcript.is_file() and "smoke test" in transcript.read_text(encoding="utf-8").lower(),
              "the transcript lacks the phrase")
        check("smoke test" in text_of(view), view["rows"])
        check(1 < view["duration_s"] < 30, view["duration_s"])
        check(hashlib.sha256(audio.read_bytes()).hexdigest() == original_hash, "the source file changed")
        check(not list(output.iterdir()), "a transcript reached the export folder without an export")
        rename = client.call("command", {"kind": "rename_session", "payload": {"session_id": ident, "title": "Smoke Renamed"}})
        wait_until(lambda: client.call("command.result", {"id": rename["command_id"]}).get("done_at"), ns.timeout, "rename command")
        renamed = wait_until(lambda: (v := client.call("library.recording", {"id": ident}))["title"] == "Smoke Renamed" and v,
                             ns.timeout, "renamed recording")
        check("Smoke Renamed" in renamed["transcript_path"], renamed["transcript_path"])
        summary = wait_until(lambda: (s := client.call("library.recording", {"id": ident})["summary"])["status"] not in UNSETTLED and s,
                             ns.timeout, "a settled summary")
        print(json.dumps({"summary_status": summary["status"], "summary_error": summary["error"]}), flush=True)
        if ns.summary == "required":
            check(summary["status"] == "ready" and summary["text"], summary)
        removals = removal_failures(client.call, ident)
        check(not removals, removals)
        client.call("transcripts.review", {"id": ident, "action": "delete"})
        check(client.call("library.recording", {"id": ident})["deleted"] is True, "delete did not mark it deleted")
        check(Path(renamed["transcript_path"]).is_file(), "a delete removed the transcript file")
        client.call("transcripts.review", {"id": ident, "action": "restore"})
        check(client.call("library.recording", {"id": ident})["deleted"] is False, "restore did not bring it back")
        client_probe = subprocess.Popen(app_argv + ["--client"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        probe_client = RpcClient.over_process(client_probe)
        check(probe_client.call("ping")["ok"] is True, "the --client core did not answer ok")
        probe_client.close(); probe_client.join(10)
        check(client_probe.wait(timeout=10) == 0, "the --client core did not exit 0")
        second = subprocess.Popen(app_argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        second.wait(timeout=10)
        check(second.returncode != 0, "second native app instance was accepted")
        client.close(); client.join(10)
        check(proc.wait(timeout=10) == 0, "the core did not exit 0")
        reopened = subprocess.Popen(app_argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        reopened_client = RpcClient.over_process(reopened)
        check(reopened_client.call("settings.get").get("transcripts_dir") == str(output), "the export folder did not survive a restart")
        check(reopened_client.call("library.recording", {"id": ident})["title"] == "Smoke Renamed", "the title did not survive a restart")
        reopened_client.close(); reopened_client.join(10)
        check(reopened.wait(timeout=10) == 0, "the restarted core did not exit 0")
        print(json.dumps({"ok": True, "root": str(root), "transcript": str(transcript),
                          "renamed": renamed["transcript_path"], "summary_status": summary["status"]}, indent=2))
        status = 0
    except CheckFailed as failed:
        print(json.dumps({"ok": False, "error": f"check failed: {failed}", "root": str(root)}), flush=True)
        status = 1
    finally:
        if proc.poll() is None:
            try: client.close()
            except Exception: pass
            try: proc.terminate(); proc.wait(timeout=5)
            except Exception: proc.kill()
        if not ns.keep:
            shutil.rmtree(root, ignore_errors=True)
    return status


if __name__ == "__main__":
    raise SystemExit(main())
