"""``library.audio`` and ``storage.usage`` (AUD-3's core half, AUD-8), through the handlers
the service list registers (``storage_service.handlers``)."""
import unittest

from tests._audio_home import AudioHome
from escuchito_core import storage_service
from escuchito_core.settings import Settings


def call(home, method, params):
    return storage_service.handlers(home.service_ctx())[method](params)


def kept(home, session, duration_s, *, status="transcribed", keep=True, **segment):
    seg = home.segment(session, status=status, duration_s=duration_s,
                       state="kept" if keep else segment.pop("state", None), **segment)
    if keep:
        path = home.paths.kept_dir / f"{seg}.m4a"
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"synthetic kept audio")
        home.conn.execute("UPDATE segments SET kept_audio_path = ? WHERE id = ?", (str(path), seg))
    return seg


class LibraryAudioTests(unittest.TestCase):
    def setUp(self):
        self.home = AudioHome(self)

    def test_a_recordings_files_come_in_order_on_the_session_clock(self):
        session = self.home.session()
        a = kept(self.home, session, 10.0)
        b = kept(self.home, session, 20.0, status="failed", keep=False)   # on the clock, no file
        c = kept(self.home, session, 30.0)

        audio = call(self.home, "library.audio", {"session_id": session})

        self.assertEqual(audio["session_id"], session)
        self.assertEqual(audio["duration_s"], 60.0)
        self.assertEqual([(f["segment_id"], f["start_s"], f["duration_s"]) for f in audio["files"]],
                         [(a, 0.0, 10.0), (c, 30.0, 30.0)])
        self.assertEqual(audio["files"][0]["path"], str(self.home.paths.kept_dir / f"{a}.m4a"))
        self.assertNotIn(b, [f["segment_id"] for f in audio["files"]])

    def test_audio_kept_by_0_2_10_is_never_offered(self):   # AUD-10
        session = self.home.session()
        legacy = self.home.paths.home / "audio" / "offline-legacy.omiopus"
        legacy.parent.mkdir()
        legacy.write_bytes(b"synthetic")
        kept(self.home, session, 10.0, keep=False, state="legacy", path=legacy)
        self.assertEqual(call(self.home, "library.audio", {"session_id": session})["files"], [])

    def test_a_kept_file_that_is_gone_is_not_offered(self):
        session = self.home.session()
        seg = kept(self.home, session, 10.0)
        (self.home.paths.kept_dir / f"{seg}.m4a").unlink()
        self.assertEqual(call(self.home, "library.audio", {"session_id": session})["files"], [])

    def test_an_unknown_recording_or_bad_params_are_refused(self):
        for params in ({"session_id": 999}, {}, None, {"session_id": "1"}, {"session_id": True}):
            with self.subTest(params=params), self.assertRaises(ValueError):
                call(self.home, "library.audio", params)


class StorageUsageTests(unittest.TestCase):
    def setUp(self):
        self.home = AudioHome(self)

    def file(self, folder, name, size):
        path = self.home.paths.home / folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * size)
        return path

    def test_kept_audio_clips_and_audio_from_before_the_upgrade_are_counted_apart(self):
        self.file("kept", "1.m4a", 100)
        self.file("kept", "2.m4a", 250)
        self.file("kept", ".keep-3-0123456789abcdef0123456789abcdef.m4a", 999)   # in flight
        self.file("clips", "1-1.m4a", 40)
        session = self.home.session()
        legacy = self.file("audio", "offline-legacy.omiopus", 1000)
        imported = self.file("staging", "sha-1.mp3", 500)
        outside = self.home.root / "original.mp3"
        outside.write_bytes(b"x" * 7000)
        for path in (legacy, legacy, imported, outside, self.home.paths.home / "audio" / "gone.omiopus"):
            self.home.segment(session, path=path, state="legacy")
        self.home.segment(session, path=self.file("staging", "mic-new.wav", 3000))   # not kept yet

        usage = call(self.home, "storage.usage", None)

        self.assertEqual(usage["kept"], {"bytes": 350, "files": 2})
        self.assertEqual(usage["clips"], {"bytes": 40, "files": 1})
        self.assertEqual(usage["before_upgrade"], {"bytes": 1500, "files": 2})

    def test_an_empty_home_uses_nothing(self):
        usage = call(self.home, "storage.usage", {})
        self.assertEqual((usage["kept"], usage["clips"], usage["before_upgrade"]),
                         ({"bytes": 0, "files": 0},) * 3)

    def test_the_disk_warning_follows_the_floor_setting(self):   # SAT-34: floor above free space
        for floor, low in ((10000, True), (0, False)):
            with self.subTest(floor=floor):
                self.home.settings = Settings(disk_free_floor_gb=floor)
                disk = call(self.home, "storage.usage", None)["disk"]
                self.assertGreater(disk["free_bytes"], 0)
                self.assertGreaterEqual(disk["total_bytes"], disk["free_bytes"])
                self.assertEqual((disk["floor_gb"], disk["low"]), (floor, low))


if __name__ == "__main__":
    unittest.main()
