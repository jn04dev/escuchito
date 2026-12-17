"""Verify every RPC method and push event of spec Appendix B is registered (L26)."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import escuchito_core
from escuchito_core import config, services
from escuchito_core.app_service import AppService

EXPECTED_METHODS = frozenset({
    # Kept / changed from 0.2.10
    "ping",
    "status",
    "settings.get",
    "settings.set",
    "command",
    "command.result",
    "device.claim",
    "device.rename",
    "device.recognise.scan",
    "device.recognise.check",
    "device.recognise.forget",
    "device.recognise.dismiss",
    "device.empty.start",
    "device.empty.prepare",
    "device.empty.confirm",
    "device.empty.cancel",
    "device.empty.dismiss",
    "transcripts.empty_deleted",
    "transcripts.batch",
    "transcripts.review",
    "shutdown",
    "health",
    # New in 1.0.0 (spec Appendix B, rev 4+ incl. processes.restart_worker)
    "library.days",
    "library.calendar",
    "library.search",
    "library.recording",
    "library.audio",
    "library.retry_summary",
    "library.retry_part",
    "speakers.queue",
    "speakers.name",
    "speakers.unname",
    "speakers.merge",
    "speakers.move_turn",
    "speakers.undo",
    "speakers.suggestion",
    "speakers.dismiss",
    "speakers.retry",
    "people.list",
    "people.rename",
    "people.delete",
    "people.delete_voiceprints",
    "export.write",
    "models.list",
    "models.download",
    "models.cancel",
    "models.remove_obsolete",
    "storage.usage",
    "processes.restart_worker",
    # New in 1.1.0 (multi-device USB recorders, multi-pendant switcher, buttonless confirm)
    "usb.resolve_volume",
    "usb.status",
    "usb.eject",
    "device.pendants.list",
    "device.pendants.switch",
    "device.pendants.forget",
    "device.claim.confirm",
    # New in 1.2.0 (signed in-app auto-updater)
    "updater.status",
    "updater.check",
    "updater.install",
    "updater.cancel",
    # New in 1.3.0 (auto-matched speakers: Undo or Keep)
    "speakers.auto",
})

REMOVED_METHODS = frozenset({
    "jev.status",
    "jev.check",
    "jev.recheck",
    "summary.generate",
    "summary.status",
    "transcripts.decisions",
    "transcripts.export_decisions",
    "transcripts.list",
    "transcripts.preview",
})

EXPECTED_PUSHES = frozenset({
    "status",
    "event",
    "command_result",
    "claim_progress",
    "library_changed",
    "job_progress",
})


class _FakeRpcServer:
    def __init__(self):
        self.handlers: dict = {}
        self.pushes: list = []

    def register(self, name, handler):
        self.handlers[name] = handler

    def push_event(self, event, payload):
        self.pushes.append((event, payload))


class ContractFinalTests(unittest.TestCase):
    def test_app_service_registers_exact_appendix_b_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            tx = root / "transcripts"
            home.mkdir()
            tx.mkdir()
            env = {config.ENV_HOME: str(home), config.ENV_TRANSCRIPTS: str(tx)}
            with mock.patch.dict(os.environ, env, clear=False):
                svc = AppService()
                server = _FakeRpcServer()
                try:
                    svc._register(server)
                    registered = frozenset(server.handlers.keys())
                    self.assertEqual(registered, EXPECTED_METHODS)
                    self.assertEqual(registered & REMOVED_METHODS, frozenset())
                    self.assertEqual(services.PUSHES, EXPECTED_PUSHES)
                    ping_reply = server.handlers["ping"]({})
                    self.assertEqual(ping_reply, {"version": escuchito_core.__version__, "ok": True})
                finally:
                    svc._stop.set()


if __name__ == "__main__":
    unittest.main()
