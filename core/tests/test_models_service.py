"""``models.list``, ``models.download`` and ``models.cancel`` (MOD-4 to MOD-7, NFR-5,
PKG-3; spec appendix B), driven through ``models.service.handlers`` against stand-in
files served from loopback.
"""
import socket
import threading
import time
import unittest
from unittest import mock

from escuchito_core import services
from escuchito_core.models import store

from tests.models_fixtures import ModelWorld

MODEL = bytes(range(256)) * 300  # 76,800 bytes


class ListTests(unittest.TestCase):
    def test_list_shows_each_model_installed_or_not_where_and_its_notice(self):
        # MOD-4: installed or not and where it was found; PKG-3: the notice at download.
        with ModelWorld() as world:
            world.offer("speech-1", MODEL, notice="Speech notice, CC BY 4.0", licence="CC-BY-4.0")
            world.offer("voice-1", MODEL[:999], kind="voiceprint")
            own = world.install("voice-1", MODEL[:999])
            listed = world.call("models.list")
        self.assertEqual(listed["folder"], str(world.paths.models_dir))
        self.assertEqual([(m["id"], m["kind"], m["size"], m["licence"], m["notice"]) for m in listed["models"]], [
            ("speech-1", "speech", len(MODEL), "CC-BY-4.0", "Speech notice, CC BY 4.0"),
            ("voice-1", "voiceprint", 999, "MIT", "voice-1 notice")])
        speech, voice = listed["models"]
        self.assertEqual((speech["installed"], speech["where"], speech["path"], speech["downloaded"], speech["job_id"]),
                         (False, None, None, 0, None))
        self.assertEqual((voice["installed"], voice["where"], voice["path"]), (True, "app", str(own)))


class ContractTests(unittest.TestCase):
    def test_the_module_serves_exactly_its_three_methods_through_the_service_list(self):
        from escuchito_core.models import service as models_service
        with ModelWorld() as world:
            app = {name: (lambda params: None) for name in services.KEPT | services.CHANGED}
            table = services.collect(app, world.ctx)
            own = set(models_service.handlers(world.ctx))
        self.assertEqual(own, {"models.list", "models.download", "models.cancel"})
        self.assertLessEqual(own, set(table) - services.KEPT - services.CHANGED)  # other lanes fill theirs


class CancelTests(unittest.TestCase):
    def test_cancel_stops_the_download_and_removes_its_partial_file(self):
        with ModelWorld() as world:
            world.offer("speech-1", MODEL)
            world.server.pause = 0.05  # about 1 s for the whole file
            job_id = world.call("models.download", {"id": "speech-1"})["job_id"]
            deadline = time.monotonic() + 10
            while store.downloaded("speech-1", world.paths) == 0 and time.monotonic() < deadline:
                time.sleep(0.005)
            self.assertEqual(world.call("models.cancel", {"id": "speech-1"}), {"cancelled": True})
            final = world.pushes.final(job_id)
            self.assertEqual(final["state"], "cancelled")
            listed = world.call("models.list")["models"][0]
            self.assertEqual((listed["installed"], listed["downloaded"], listed["job_id"]), (False, 0, None))
            self.assertEqual(world.call("models.cancel", {"id": "speech-1"}), {"cancelled": False})


class StartTests(unittest.TestCase):
    def test_a_second_download_of_the_same_model_joins_the_running_one(self):
        with ModelWorld() as world:
            world.offer("speech-1", MODEL)
            world.server.pause = 0.05
            first = world.call("models.download", {"id": "speech-1"})["job_id"]
            self.assertEqual(world.call("models.download", {"id": "speech-1"}), {"job_id": first})
            self.assertEqual(world.call("models.list")["models"][0]["job_id"], first)
            self.assertEqual(world.pushes.final(first)["state"], "done")
            self.assertEqual(len(world.server.requests), 1)

    def test_an_installed_model_is_not_downloaded_again(self):
        with ModelWorld() as world:
            world.offer("speech-1", MODEL)
            path = world.install("speech-1", MODEL)
            final = world.download("speech-1")
            self.assertEqual(final["state"], "done")
            self.assertEqual((final["result"]["installed"], final["result"]["path"]), (True, str(path)))
            self.assertEqual(world.server.requests, [])

    def test_an_unknown_model_or_no_id_is_refused(self):
        with ModelWorld() as world:
            for params in ({"id": "nope"}, {}, None, {"id": 3}):
                with self.subTest(params=params), self.assertRaises((KeyError, ValueError)):
                    world.call("models.download", params)


class UserActionTests(unittest.TestCase):
    """MOD-5: a download starts only by a user action; SAT-28 at the core."""

    def test_nothing_but_models_download_opens_a_connection(self):
        with ModelWorld() as world:
            world.offer("speech-1", MODEL, shared_cache=True)
            with mock.patch.object(socket, "create_connection", side_effect=AssertionError("network")), \
                    mock.patch.object(socket.socket, "connect", side_effect=AssertionError("network")):
                world.methods.update(__import__("escuchito_core.models.service", fromlist=["x"]).handlers(world.ctx))
                world.call("models.list")
                world.call("models.cancel", {"id": "speech-1"})
                store.resolve("speech-1", world.paths)
                store.health_check(world.paths, type("S", (), {"model": "speech-1"})())
            self.assertEqual(world.server.requests, [])

    def test_the_call_returns_at_once_and_other_calls_answer_while_it_runs(self):
        with ModelWorld() as world:
            world.offer("speech-1", MODEL)
            world.server.pause = 0.1  # about 2 s for the whole file
            started = time.monotonic()
            job_id = world.call("models.download", {"id": "speech-1"})["job_id"]
            self.assertLess(time.monotonic() - started, 1.0)
            started = time.monotonic()
            self.assertEqual(world.call("models.list")["models"][0]["job_id"], job_id)
            self.assertLess(time.monotonic() - started, 1.0)
            self.assertEqual(world.pushes.final(job_id)["state"], "done")
            self.assertTrue([p for p in world.pushes.of(job_id) if p["state"] == "running"])


class Sat6SharedModelTests(unittest.TestCase):
    """SAT-6 at the core (the engine half, SAT-4, is lane L05's)."""

    def test_listed_from_the_shared_cache_offline_then_not_installed_once_its_link_breaks(self):
        with ModelWorld() as world:
            world.offer("speech-1", MODEL, shared_cache=True)
            link = world.put_in_cache("speech-1", MODEL)
            settings = type("S", (), {"model": "speech-1"})()
            with mock.patch.object(socket, "create_connection", side_effect=AssertionError("network")), \
                    mock.patch.object(socket.socket, "connect", side_effect=AssertionError("network")):
                listed = world.call("models.list")["models"][0]
                self.assertEqual((listed["installed"], listed["where"], listed["path"]),
                                 (True, "shared cache", str(link)))
                self.assertEqual(store.health_check(world.paths, settings)["status"], "ok")
                self.assertEqual(store.resolve("speech-1", world.paths), link)
            link.unlink()
            link.symlink_to(link.parent / "gone")  # a broken link
            listed = world.call("models.list")["models"][0]
            self.assertEqual((listed["installed"], listed["where"], listed["problem"]), (False, None, None))
            self.assertEqual(store.health_check(world.paths, settings)["status"], "warning")
            final = world.download("speech-1")  # the download it offers
            self.assertEqual(final["state"], "done", final)
            self.assertEqual(final["result"]["where"], "app")
            self.assertTrue(link.is_symlink() and not link.exists())  # the cache is left as it was


if __name__ == "__main__":
    unittest.main()
