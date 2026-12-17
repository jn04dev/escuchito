"""Contracts of the seams lane L03 leaves for the core lanes (plan 6.2).

The filling lanes keep these green: a stub's names and arguments are a contract, and a
lane that needs one changed asks the coordinator rather than editing this file.
"""
import importlib
import inspect
import threading
import unittest
import unittest.mock

from escuchito_core import app_tasks, reconciler, services
from escuchito_core.asr import attempts
from escuchito_core.db import connect, migrate
from escuchito_core.models import store

# Spec appendix B, written out from the spec text, not from services.py.
KEPT = {"ping", "status", "settings.get", "settings.set", "command", "command.result",
        "device.claim", "device.rename", "device.recognise.scan", "device.recognise.check",
        "device.recognise.forget", "device.recognise.dismiss", "device.empty.start",
        "device.empty.prepare", "device.empty.confirm", "device.empty.cancel",
        "device.empty.dismiss", "transcripts.empty_deleted", "transcripts.batch",
        "transcripts.review", "shutdown"}
CHANGED = {"health"}
NEW = {"library.days", "library.calendar", "library.search", "library.recording",
       "library.audio", "library.retry_summary", "library.retry_part",
       "speakers.queue", "speakers.name", "speakers.unname", "speakers.merge",
       "speakers.move_turn", "speakers.undo", "speakers.suggestion", "speakers.dismiss",
       "speakers.retry", "people.list", "people.rename", "people.delete",
       "people.delete_voiceprints", "export.write", "models.list", "models.download",
       "models.cancel", "models.remove_obsolete", "storage.usage", "processes.restart_worker",
       "usb.resolve_volume", "usb.status", "usb.eject",
       "device.pendants.list", "device.pendants.switch", "device.pendants.forget", "device.claim.confirm",
       "updater.status", "updater.check", "updater.install", "updater.cancel",
       "speakers.auto"}
REMOVED = {"jev.connect", "jev.disconnect", "jev.test", "summary.status", "summary.download",
           "transcripts.decisions", "transcripts.export_decisions", "transcripts.list",
           "transcripts.preview"}
PUSHES = {"status", "event", "command_result", "claim_progress", "library_changed", "job_progress"}
# The new methods a lane has filled since L03 wrote its stubs: these are served too.
FILLED = {"library.days", "library.calendar", "library.search", "library.recording"}   # lane L10
FILLED |= {"library.retry_part", "processes.restart_worker"}   # L04
FILLED |= {"library.retry_summary"}   # L08
FILLED |= {"models.list", "models.download", "models.cancel"}   # L06
FILLED |= {"library.audio", "storage.usage", "models.remove_obsolete"}   # L09
FILLED |= {"export.write"}   # L13
FILLED |= {"speakers.queue", "speakers.name", "speakers.unname", "speakers.merge", "speakers.move_turn",
           "speakers.undo", "speakers.suggestion", "speakers.dismiss", "speakers.retry", "people.list",
           "people.rename", "people.delete", "people.delete_voiceprints"}   # L12
FILLED |= {"usb.resolve_volume", "usb.status", "usb.eject"}   # v1.1 Phase 1A
FILLED |= {"device.pendants.list", "device.pendants.switch", "device.pendants.forget", "device.claim.confirm"}   # v1.1 Phase 2A
FILLED |= {"updater.status", "updater.check", "updater.install", "updater.cancel"}   # v1.2 updater
FILLED |= {"speakers.auto"}   # v1.3 auto-matched speakers
# Plan 6.2: which module fills which methods.
OWNERS = {
    "escuchito_core.library.service": {"library.days", "library.calendar", "library.search", "library.recording"},
    "escuchito_core.storage_service": {"library.audio", "storage.usage", "models.remove_obsolete"},
    "escuchito_core.summary_service": {"library.retry_summary"},
    "escuchito_core.asr.retry_service": {"library.retry_part"},
    "escuchito_core.speakers.service": {n for n in NEW if n.startswith("speakers.")},
    "escuchito_core.speakers.people_service": {n for n in NEW if n.startswith("people.")},
    "escuchito_core.export_service": {"export.write"},
    "escuchito_core.models.service": {"models.list", "models.download", "models.cancel"},
    "escuchito_core.worker_restart_service": {"processes.restart_worker"},
    "escuchito_core.usb_service": {"usb.resolve_volume", "usb.status", "usb.eject"},
    "escuchito_core.pendant_service": {"device.pendants.list", "device.pendants.switch",
                                       "device.pendants.forget", "device.claim.confirm"},
    "escuchito_core.updater.service": {"updater.status", "updater.check",
                                       "updater.install", "updater.cancel"},
}


def ctx():
    return services.ServiceContext(conn=lambda: None, paths=lambda: None, settings=lambda: None,
                                   jobs=None, push=lambda *a: None, blocked_reason=lambda: None,
                                   stop=threading.Event())


def kept_table(names=KEPT | CHANGED):
    return {name: (lambda params, name=name: name) for name in names}


class ServiceListContractTests(unittest.TestCase):
    def test_the_lists_are_appendix_b(self):
        self.assertEqual(set(services.KEPT), KEPT)
        self.assertEqual(set(services.CHANGED), CHANGED)
        self.assertEqual(set(services.NEW), NEW)
        self.assertEqual(set(services.APPENDIX_B), KEPT | CHANGED | NEW)
        self.assertEqual(set(services.PUSHES), PUSHES)
        self.assertFalse(services.APPENDIX_B & REMOVED)

    def test_each_module_owns_its_plan_methods(self):
        self.assertEqual({m.__name__: set(names) for m, names in services.MODULES}, OWNERS)

    def test_every_service_module_exports_handlers_of_ctx(self):
        for module, _names in services.MODULES:
            with self.subTest(module=module.__name__):
                self.assertEqual(list(inspect.signature(module.handlers).parameters), ["ctx"])
                self.assertIsInstance(module.handlers(ctx()), dict)

    def test_collect_serves_exactly_kept_changed_and_the_filled_methods(self):
        table = services.collect(kept_table(), ctx())
        self.assertEqual(set(table), KEPT | CHANGED | FILLED)
        self.assertEqual(table["health"](None), "health")

    def test_a_name_outside_appendix_b_is_refused(self):
        for name in ("jev.connect", "transcripts.list", "library.everything"):
            with self.subTest(name=name), self.assertRaises(services.ServiceListError):
                services.collect(kept_table(KEPT | {name}), ctx())

    def test_the_app_may_not_serve_a_new_method_itself(self):
        with self.assertRaises(services.ServiceListError):
            services.collect(kept_table(KEPT | {"library.days"}), ctx())

    def test_a_module_may_serve_only_its_own_methods_and_never_one_twice(self):
        export_service = importlib.import_module("escuchito_core.export_service")
        for served in ({"export.write": print, "models.list": print},   # not its method
                       {"health": print},                              # the app's method
                       {"export.everything": print}):                  # outside appendix B
            with self.subTest(served=sorted(served)), self.assertRaises(services.ServiceListError):
                original = export_service.handlers
                export_service.handlers = lambda ctx, served=served: dict(served)
                try:
                    services.collect(kept_table(), ctx())
                finally:
                    export_service.handlers = original
        table = None
        original = export_service.handlers
        export_service.handlers = lambda ctx: {"export.write": print}
        try:
            table = services.collect(kept_table(), ctx())
        finally:
            export_service.handlers = original
        self.assertIs(table["export.write"], print)

    def test_a_name_served_twice_is_refused(self):
        export_service = importlib.import_module("escuchito_core.export_service")
        twice = services.MODULES + ((export_service, frozenset({"export.write"})),)
        original = export_service.handlers
        export_service.handlers = lambda ctx: {"export.write": print}
        try:
            with unittest.mock.patch.object(services, "MODULES", twice), \
                    self.assertRaisesRegex(services.ServiceListError, "already served"):
                services.collect(kept_table(), ctx())
        finally:
            export_service.handlers = original

    def test_register_puts_every_collected_handler_on_the_server(self):
        registered = {}

        class Server:
            def register(self, name, fn):
                registered[name] = fn
        table = services.register(Server(), kept_table(), ctx())
        self.assertEqual(registered, table)

    def test_context_names(self):
        self.assertEqual([f for f in services.ServiceContext.__dataclass_fields__],
                         ["conn", "paths", "settings", "jobs", "push", "blocked_reason", "stop"])


class ReconcilerAndTaskListTests(unittest.TestCase):
    def test_four_steps_in_plan_order(self):
        names = [(name, step.__module__) for name, step in reconciler.STEPS]
        self.assertEqual(names, [("index", "escuchito_core.library.index"),
                                 ("keep_audio", "escuchito_core.audio_store"),
                                 ("speakers", "escuchito_core.speakers.job"),
                                 ("voiceprints", "escuchito_core.speakers.voice_job")])
        for _name, step in reconciler.STEPS:
            self.assertEqual(step.__name__, "reconcile_step")
            self.assertEqual(list(inspect.signature(step).parameters), ["ctx"])

    def test_four_app_tasks_in_plan_order(self):
        entries = [(name, fn.__module__, fn.__name__) for name, fn in app_tasks.TASKS]
        self.assertEqual(entries, [("local-review", "escuchito_core.summary_loop", "run"),
                                   ("audio-expiry", "escuchito_core.audio_store", "expire_loop"),
                                   ("library-fill", "escuchito_core.library.index", "fill_job"),
                                   ("auto-update", "escuchito_core.updater.auto", "run")])
        for _name, fn, *_ in app_tasks.TASKS:
            self.assertEqual(list(inspect.signature(fn).parameters), ["ctx"])

    def test_context_names(self):
        self.assertEqual(list(reconciler.ReconcileContext.__dataclass_fields__),
                         ["conn", "paths", "settings", "clock", "first_tick",
                          "transcription_waiting", "between_units", "stop", "stop_marker_at_start"])


class ConfigPathTests(unittest.TestCase):
    def test_the_four_1_0_0_folders_are_named_under_the_home_and_not_made_early(self):
        import tempfile
        from pathlib import Path
        from escuchito_core.config import Paths
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            paths = Paths(home=home, transcripts_dir=Path(tmp) / "out")
            self.assertEqual((paths.kept_dir, paths.clips_dir, paths.models_dir, paths.backups_dir),
                             (home / "kept", home / "clips", home / "models", home / "backups"))
            paths.ensure_dirs()
            self.assertEqual(sorted(p.name for p in home.iterdir()), ["locks", "staging"])


class ModelStoreContractTests(unittest.TestCase):
    def test_speech_model_id_and_obsolete_repositories(self):
        self.assertEqual(store.SPEECH_MODEL_ID, "parakeet-ultra-Q8_0")
        self.assertEqual(store.obsolete_repos(), ["mlx-community/whisper-large-v3-turbo",
                                                  "mlx-community/Qwen3-4B-Instruct-2507-4bit"])
        store.obsolete_repos().append("x")  # a copy: callers cannot widen the list
        self.assertEqual(len(store.obsolete_repos()), 2)

    def test_signatures(self):
        self.assertEqual(list(inspect.signature(store.resolve).parameters), ["model_id", "paths"])
        self.assertEqual(list(inspect.signature(store.health_check).parameters), ["paths", "settings"])

    def test_health_check_is_one_health_row(self):
        class S:
            model = store.SPEECH_MODEL_ID
        row = store.health_check(None, S())
        self.assertEqual(set(row), {"id", "status", "detail"})
        self.assertEqual(row["id"], "model")
        self.assertIn(row["status"], ("ok", "warning", "error"))


class AttemptsContractTests(unittest.TestCase):
    def setUp(self):
        self.conn = connect(":memory:")
        migrate(self.conn)
        self.addCleanup(self.conn.close)
        now = "2026-11-19T12:00:00+00:00"
        self.session = self.conn.execute(
            "INSERT INTO sessions(uuid,kind,status,started_at,created_at,updated_at) VALUES ('s','live','ended',?,?,?)",
            (now, now, now)).lastrowid
        self.segment = self.conn.execute(
            "INSERT INTO segments(session_id,seq,source,status,started_at,start_reason) VALUES (?,1,'mic','transcribing',?,'user_start')",
            (self.session, now)).lastrowid

    def count(self, kind):
        table, column, row = (("segments", "asr_attempts", self.segment) if kind == "segment"
                              else ("sessions", "speaker_attempts", self.session))
        return self.conn.execute(f"SELECT {column} FROM {table} WHERE id=?", (row,)).fetchone()[0]

    def test_both_kinds_requeue_once_then_fail_and_reset_to_zero(self):
        for kind, row in (("segment", self.segment), ("speakers", self.session)):
            with self.subTest(kind=kind):
                self.assertEqual(attempts.count_reclaim(self.conn, kind, row, None), "requeued")
                self.assertEqual(self.count(kind), 1)
                self.assertEqual(attempts.count_reclaim(self.conn, kind, row, None), "failed")
                self.assertEqual(self.count(kind), 2)
                attempts.reset(self.conn, kind, row)
                self.assertEqual(self.count(kind), 0)

    def test_the_counter_is_the_only_thing_changed(self):
        before = self.conn.execute("SELECT status FROM segments WHERE id=?", (self.segment,)).fetchone()[0]
        attempts.count_reclaim(self.conn, "segment", self.segment, None)
        attempts.count_reclaim(self.conn, "segment", self.segment, None)
        self.assertEqual(self.conn.execute("SELECT status FROM segments WHERE id=?", (self.segment,)).fetchone()[0], before)

    def test_unknown_kind_and_missing_row_are_refused(self):
        with self.assertRaises(ValueError):
            attempts.count_reclaim(self.conn, "summary", self.segment, None)
        with self.assertRaises(ValueError):
            attempts.reset(self.conn, "summary", self.segment)
        with self.assertRaises(LookupError):
            attempts.count_reclaim(self.conn, "segment", 9999, None)

    def test_the_stub_marker_is_absent(self):
        attempts.mark_deliberate_stop(None)
        self.assertEqual(attempts.count_reclaim(self.conn, "segment", self.segment, None), "requeued")
        attempts.clear_stop_marker(None)

    def test_signatures(self):
        sig = lambda fn: list(inspect.signature(fn).parameters)
        self.assertEqual(sig(attempts.count_reclaim), ["conn", "kind", "row_id", "paths"])
        self.assertEqual(sig(attempts.reset), ["conn", "kind", "row_id"])
        self.assertEqual(sig(attempts.mark_deliberate_stop), ["paths"])
        self.assertEqual(sig(attempts.clear_stop_marker), ["paths"])


if __name__ == "__main__":
    unittest.main()
