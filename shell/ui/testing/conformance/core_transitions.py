"""The capture transitions of the fake core's conformance cases (``cases.json`` ``transitions``),
on the real core: each starts the app (its processes not started) on a scratch store, reaches a
capture state through the core's own session code, sends the command steps to the mic
controller, and keeps what ``status`` says after each, with whether a setting refused while busy
is accepted. ``core_answers.py`` calls ``transition`` for each case.
"""
from __future__ import annotations

import sys
import tempfile
import wave
from pathlib import Path
from types import SimpleNamespace

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "core"))

from escuchito_core.app_service import AppService  # noqa: E402
from escuchito_core.capture.controller import MicCaptureController  # noqa: E402
from escuchito_core.db import open_db  # noqa: E402
from escuchito_core.pipeline.failover import FailoverEngine  # noqa: E402
from escuchito_core.pipeline.sessions import SessionEngine  # noqa: E402
from escuchito_core.pipeline.transcribe import TranscriptionDriver  # noqa: E402
from escuchito_core.settings import Settings  # noqa: E402


class Source:
    """``MicCaptureSource`` as the mic controller uses it (start, stop, ``writer``): five
    seconds of silence written to the staging WAV, no device."""

    def __init__(self, device, on_frames):
        self.overflow_events, self.writer = 0, None

    def start(self, wav_path):
        with wave.open(str(wav_path), "wb") as out:
            out.setnchannels(1), out.setsampwidth(2), out.setframerate(16000)
            out.writeframes(b"\0\0" * 80000)
        self.writer = SimpleNamespace(frames_written=80000, overflow_events=0)

    def stop(self):
        return None


def seen(app: AppService) -> dict:
    """What the front end reads of the app's state: ``status`` (``_snapshot``) and whether a
    setting refused while busy (``source``) is accepted, put back when it is."""
    snap = app._snapshot()
    session = snap["session"]
    try:
        app._settings_set({"values": {"source": "omi"}})
        app._settings_set({"values": {"source": "mic"}})
        accepted = True
    except Exception:  # noqa: BLE001 - refused while busy
        accepted = False
    return {"state": snap["state"], "session": session and {key: session[key] for key in ("status", "live_state")},
            "transcribing": [sorted(row) for row in snap["queue"] if row["status"] == "transcribing"],
            "busy_setting_accepted": accepted}


def transition(case: dict, base: dict) -> dict:
    """A capture state reached through the core's own code, then each command step as the
    supervisor dispatches it to the mic controller (``CaptureRouter`` sends ``end_session`` to
    the mic when no source is live, ``device_controller.py:694-696``). ``paused`` is a device
    link that died (``FailoverEngine.source_died``); ``transcribing`` a part the worker claimed
    (``TranscriptionDriver.claim_next``) after a recording was stopped and finished."""
    with tempfile.TemporaryDirectory(prefix="l16-conformance-") as tmp:
        root = Path(tmp)
        app = AppService(home=root / "home", transcripts_dir=root / "out", settings=Settings(**base))
        for name in ("_shutdown_children", "_restart_children", "_start_children"):
            setattr(app, name, lambda *a, **k: None)
        conn = open_db(app.paths.store)
        try:
            sessions = SessionEngine(conn)
            mic = MicCaptureController(conn, app.paths, sessions, source_factory=Source)
            if case["from"] in ("recording", "transcribing"):
                mic.start_capture({"device": None})
            if case["from"] == "transcribing":
                mic.stop_capture(None), mic.end_session(None)
                TranscriptionDriver(conn, backend=None).claim_next()
            if case["from"] == "paused":
                failover = FailoverEngine(conn, session_engine=sessions)
                segment = sessions.start(source="omi", kind="live")[1]
                failover.source_died(segment, failover.bind_capture_link(segment), duration_s=5.0, frame_count=80000)
            steps = [seen(app)]
            for kind in case["steps"]:
                getattr(mic, kind)(None)
                steps.append(seen(app))
        finally:
            conn.close()
    return {"name": case["name"], "seen": steps}


def status_device_fields(base: dict) -> list:
    """The field names of ``status``'s ``device`` (``AppService._snapshot``) on a scratch home."""
    with tempfile.TemporaryDirectory(prefix="l16-conformance-") as tmp:
        root = Path(tmp)
        app = AppService(home=root / "home", transcripts_dir=root / "out", settings=Settings(**base))
        return sorted(app._snapshot()["device"])
