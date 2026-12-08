"""The ASR seam and the ``transcribe_cpp`` backend (ENG-1 to ENG-6, ENG-8, ENG-11), lane L05.

Offline: the engine is the stand-in package of ``tests/_fake_transcribe_cpp.py``, and the
model file is an empty file that ``models.store.resolve`` (L06's seam, patched here)
names. The real engine and model run in ``test_engine_live``, behind its switch.
"""
import dataclasses
import logging
import os
import subprocess
import sys
import tempfile
import tracemalloc
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from escuchito_core.asr import (
    ASRBackend,
    Segment,
    TranscriptionResult,
    get_backend,
    read_wav_pcm16,
)
from escuchito_core.asr.backend import CHANNELS, SAMPLE_RATE, SAMPLE_WIDTH
from escuchito_core.models.store import SPEECH_MODEL_ID
from tests import _fake_transcribe_cpp as fake

CORE_DIR = Path(__file__).resolve().parent.parent


def _write_wav(path: Path, pcm: bytes, rate=SAMPLE_RATE, channels=CHANNELS, width=SAMPLE_WIDTH):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(width)
        w.setframerate(rate)
        w.writeframes(pcm)


class SeamContractTest(unittest.TestCase):
    def test_result_and_segment_are_immutable_value_types(self):
        seg = Segment(1.0, 2.0, "hi")
        res = TranscriptionResult(text="hi", language="en", segments=[seg])
        self.assertEqual((seg.text, res.language, res.segments[0].start), ("hi", "en", 1.0))
        with self.assertRaises(Exception):
            seg.text = "no"  # frozen dataclass

    def test_result_defaults_to_empty_segments_and_no_words(self):
        res = TranscriptionResult(text="", language=None)
        self.assertEqual((res.segments, res.words), ([], None))

    def test_abstract_backend_cannot_be_instantiated(self):
        with self.assertRaises(TypeError):
            ASRBackend()

    def test_get_backend_rejects_unknown_engine(self):
        with self.assertRaises(ValueError):
            get_backend("nope", model_id=SPEECH_MODEL_ID, paths=SimpleNamespace())

    def test_the_mlx_backend_is_gone(self):
        """ENG-1 and REM-4: ``asr/mlx_backend.py`` is removed, with its name."""
        with self.assertRaises(ValueError):
            get_backend("mlx", model_id=SPEECH_MODEL_ID, paths=SimpleNamespace())
        with self.assertRaises(ModuleNotFoundError):
            __import__("escuchito_core.asr.mlx_backend")


class WorkerBackendTest(unittest.TestCase):
    """ENG-1 at the worker's one seam (plan 6.2), with L03's store stub as it is."""

    def test_get_backend_gives_the_transcribe_cpp_backend_by_default(self):
        from escuchito_core.asr.transcribe_cpp_backend import TranscribeCppBackend

        backend = get_backend(model_id=SPEECH_MODEL_ID, paths=SimpleNamespace())
        self.assertIsInstance(backend, TranscribeCppBackend)
        self.assertEqual(backend.name, SPEECH_MODEL_ID)

    def test_the_worker_backend_is_built_from_the_model_setting_and_the_paths(self):
        from escuchito_core import asr
        from escuchito_core.asr.transcribe_cpp_backend import TranscribeCppBackend
        from escuchito_core.settings import Settings

        paths = SimpleNamespace(home=Path("/nonexistent-scratch-home"))
        calls = []
        with mock.patch("escuchito_core.models.store.resolve",
                        side_effect=lambda model_id, p: calls.append((model_id, p))):
            backend = asr.worker_backend(Settings(), paths)
            self.assertIsInstance(backend, TranscribeCppBackend)
            self.assertFalse(backend.available())
        self.assertEqual(calls, [(Settings().model, paths)])
        self.assertEqual(Settings().model, SPEECH_MODEL_ID)

    def test_with_no_model_installed_nothing_is_claimed(self):
        """L06's real store: an empty home and an empty shared cache hold no model."""
        from escuchito_core import asr
        from escuchito_core.config import Paths
        from escuchito_core.settings import Settings

        with tempfile.TemporaryDirectory() as d:
            paths = Paths(home=Path(d) / "home", transcripts_dir=Path(d) / "transcripts")
            with mock.patch.dict(os.environ, {"HF_HUB_CACHE": str(Path(d) / "hub")}):
                self.assertFalse(asr.worker_backend(Settings(), paths).available())

    def test_choosing_asking_and_releasing_the_backend_never_imports_the_engine(self):
        """The engine package loads a native library and starts Metal on import, so the
        worker imports it only when it loads a model. Checked in a clean interpreter, with
        a stand-in ``transcribe_cpp`` on the path that any import would find."""
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "transcribe_cpp.py").write_text("LOADED = True\n")
            probe = ("import sys\n"
                     f"sys.path.insert(0, {d!r})\n"
                     "from escuchito_core import asr\n"
                     "from escuchito_core.settings import Settings\n"
                     "b = asr.worker_backend(Settings(), None)\n"
                     "b.available(); b.unload()\n"
                     "print('transcribe_cpp' in sys.modules)\n")
            proc = subprocess.run([sys.executable, "-c", probe], cwd=str(CORE_DIR),
                                  capture_output=True, text=True, timeout=120)
        self.assertEqual((proc.returncode, proc.stdout.strip()), (0, "False"), proc.stderr)


class WavValidationTest(unittest.TestCase):
    def test_reads_canonical_pcm16_mono_16k(self):
        pcm = b"\x00\x01" * 1000
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "ok.wav"
            _write_wav(p, pcm)
            self.assertEqual(read_wav_pcm16(p), pcm)

    def test_rejects_wrong_sample_rate_and_stereo(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "bad.wav"
            _write_wav(p, b"\x00\x00" * 100, rate=8000)
            with self.assertRaises(ValueError):
                read_wav_pcm16(p)
            _write_wav(p, b"\x00\x00" * 200, channels=2)
            with self.assertRaises(ValueError):
                read_wav_pcm16(p)


class BackendCase(unittest.TestCase):
    """A backend over the stand-in engine, whose model ``resolve`` names (``self.found``)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.model = self.dir / "parakeet-ultra-Q8_0.gguf"
        self.model.write_bytes(b"")
        self.found = self.model
        self.paths = SimpleNamespace(home=self.dir / "home", models_dir=self.dir / "home" / "models")
        self.resolved = []
        self.engine = fake.FakeEngine()
        fake.install(self, self.engine.module())
        resolve = mock.patch("escuchito_core.models.store.resolve", side_effect=self._resolve)
        resolve.start()
        self.addCleanup(resolve.stop)

    def _resolve(self, model_id, paths):
        self.resolved.append((model_id, paths))
        return self.found

    def backend(self):
        return get_backend("transcribe_cpp", model_id=SPEECH_MODEL_ID, paths=self.paths)

    def wav(self, seconds, name="a.wav"):
        path = self.dir / name
        _write_wav(path, b"\x00\x00" * int(seconds * SAMPLE_RATE))
        return path


def times(items):
    return [(round(x.start, 3), round(x.end, 3), x.text) for x in items]


class TranscribeTest(BackendCase):
    def test_lines_and_words_come_from_the_engine_with_no_language_asked_or_returned(self):
        self.engine.outcomes = [fake.result(
            ("Hello there.", 1000, 2200, [("Hello", 1000, 1500), ("there.", 1600, 2200)]),
            ("Hola, ¿qué tal?", 3000, 4500, [("Hola,", 3000, 3400), ("¿qué", 3500, 3900), ("tal?", 4000, 4500)]),
            language="es")]
        out = self.backend().transcribe(self.wav(6))
        self.assertEqual(times(out.segments), [(1.0, 2.2, "Hello there."), (3.0, 4.5, "Hola, ¿qué tal?")])
        self.assertEqual(times(out.words), [(1.0, 1.5, "Hello"), (1.6, 2.2, "there."), (3.0, 3.4, "Hola,"),
                                            (3.5, 3.9, "¿qué"), (4.0, 4.5, "tal?")])
        self.assertEqual(out.text, "Hello there. Hola, ¿qué tal?")
        self.assertIsNone(out.language)  # OD-3: no language per recording in 1.0.0
        ((samples, kwargs),) = self.engine.runs
        self.assertIsNone(kwargs.get("language"))  # ENG-4: the engine decides per stretch
        self.assertEqual((samples.ndim, len(samples), str(samples.dtype)), (1, 6 * SAMPLE_RATE, "float32"))

    def test_a_long_recording_goes_in_pieces_and_their_times_land_on_the_recordings_clock(self):
        """700 s of silence: the last minute before the limit is one pause, so the cut is at
        its middle, 570 s (ENG-11); the second piece's times move by that much (SAT-5)."""
        self.engine.outcomes = [
            fake.result(("First.", 1000, 2000, [("First.", 1000, 2000)])),
            fake.result(("Second one.", 500, 1500, [("Second", 500, 900), ("one.", 1000, 1500)])),
        ]
        out = self.backend().transcribe(self.wav(700))
        self.assertEqual([len(samples) for samples, _ in self.engine.runs], [570 * SAMPLE_RATE, 130 * SAMPLE_RATE])
        self.assertEqual(times(out.segments), [(1.0, 2.0, "First."), (570.5, 571.5, "Second one.")])
        self.assertEqual(times(out.words), [(1.0, 2.0, "First."), (570.5, 570.9, "Second"), (571.0, 571.5, "one.")])

    def test_each_word_stays_with_its_own_line_so_a_dropped_lines_words_go_too(self):
        """The engine numbers each word's segment (``seg_index``); a degenerate segment the
        filters drop takes its own words, and only those, with it (ENG-2, ENG-5)."""
        loop = " ".join(["gracias"] * 9)
        self.engine.outcomes = [fake.result(
            (loop, 0, 3000, [(w, 300 * n, 300 * n + 250) for n, w in enumerate(loop.split())]),
            ("Hola.", 3500, 4000, [("Hola.", 3500, 4000)]))]
        out = self.backend().transcribe(self.wav(5))
        self.assertEqual((times(out.segments), times(out.words)), ([(3.5, 4.0, "Hola.")], [(3.5, 4.0, "Hola.")]))

    def test_only_one_piece_of_audio_is_held_at_a_time(self):
        """ENG-11: 25 minutes of silence go as pieces of 570, 570 and 360 s. One piece of
        570 s is its float32 samples and the PCM16 bytes they are read from; holding the
        previous piece too would add 36 MB, and the whole file as float32 is 96 MB."""
        self.engine.keep_samples = False
        self.engine.outcomes = [fake.result()] * 3
        wav = self.wav(1500)
        backend = self.backend()
        tracemalloc.start()
        try:
            backend.transcribe(wav)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertEqual([n for n, _ in self.engine.runs], [570 * SAMPLE_RATE, 570 * SAMPLE_RATE, 360 * SAMPLE_RATE])
        one_piece = 570 * SAMPLE_RATE * (4 + 2)
        self.assertLess(peak, one_piece * 1.25, f"peak {peak / 1e6:.1f} MB")


class SummaryLogTest(BackendCase):
    def test_each_recording_logs_its_length_pieces_lines_and_drops(self):
        loop = " ".join(["gracias"] * 9)
        self.engine.outcomes = [fake.result(("Hello.", 0, 500, [("Hello.", 0, 500)]),
                                            (loop, 600, 2000, [(w, 600, 2000) for w in loop.split()]))]
        with self.assertLogs("escuchito_core.asr.transcribe_cpp_backend", logging.INFO) as logs:
            self.backend().transcribe(self.wav(6))
        line = logs.records[-1].getMessage()
        for part in ("6.0s of audio", "1 piece(s)", "1 line(s)", "1 dropped", "model=parakeet-ultra-Q8_0"):
            self.assertIn(part, line)

    def test_a_word_in_no_segment_is_dropped_and_one_timed_after_its_segment_is_held(self):
        """One word numbered into no segment is dropped; one timed wholly after its segment
        is held to the segment's end (L05 row 9). The summary line counts each (E3)."""
        res = fake.result(("Hello there.", 0, 1000, [("Hello", 0, 400), ("there.", 500, 1000), ("late", 3000, 3400)]))
        stray = fake.Word("stray", 200, 300, seg_index=4)
        self.engine.outcomes = [dataclasses.replace(res, words=res.words + (stray,))]
        with self.assertLogs("escuchito_core.asr.transcribe_cpp_backend", logging.INFO) as logs:
            out = self.backend().transcribe(self.wav(6))
        self.assertEqual(times(out.words), [(0.0, 0.4, "Hello"), (0.5, 1.0, "there."), (1.0, 1.0, "late")])
        self.assertIn("1 word(s) outside their line held to its edge, 1 word(s) in no line dropped",
                      logs.records[-1].getMessage())


class NativeLogTest(BackendCase):
    def test_the_engines_messages_go_to_the_core_log_with_detail_at_debug(self):
        """Left alone, the native library writes every kernel it compiles to stderr, which
        is the worker's log file. Its callback is installed once, before the first model."""
        self.engine.outcomes = [fake.result(), fake.result()]
        backend = self.backend()
        backend.transcribe(self.wav(1))
        backend.unload()
        backend.transcribe(self.wav(1))
        self.assertEqual(self.engine.log_installs, 1)
        name = "escuchito_core.asr.transcribe_cpp_backend.native"
        with self.assertLogs(name, logging.DEBUG) as logs:
            for level, text in ((1, "loaded kernel x\n"), (2, "odd input\n"), (3, "failed y\n"), (4, "detail\n")):
                self.engine.log_handler(level, text)
        self.assertEqual([(r.levelname, r.getMessage()) for r in logs.records],
                         [("DEBUG", "loaded kernel x"), ("WARNING", "odd input"), ("ERROR", "failed y"), ("DEBUG", "detail")])


class EngineErrorTest(BackendCase):
    def test_an_engine_stop_fails_the_recording_naming_the_piece_and_the_stop(self):
        """ENG-7 as ruled (E2): ``OutputTruncated``, its ``OutputRepetition`` and ``Aborted``
        are raised exceptions, so each fails the segment (its audio kept, retryable), with
        the piece and the class in the error. The partial text they carry is not kept."""
        for stop in (fake.OutputTruncated, fake.OutputRepetition, fake.Aborted):
            with self.subTest(stop=stop.__name__):
                exc = stop("decoder output limit")
                exc.partial_result = fake.result(("Kept so far.", 0, 900, [("Kept", 0, 400), ("far.", 450, 900)]))
                self.engine.runs.clear()
                self.engine.outcomes = [fake.result(("First.", 1000, 2000, [("First.", 1000, 2000)])), exc]
                with self.assertRaises(Exception) as caught:
                    self.backend().transcribe(self.wav(700))
                message = str(caught.exception)
                for part in ("piece 2", "570.0s", stop.__name__, "decoder output limit"):
                    self.assertIn(part, message)
                self.assertIs(caught.exception.__cause__, exc)

    def test_any_other_engine_error_fails_the_recording_as_today(self):
        """ENG-7: a raised exception fails the segment at once, with its audio kept."""
        self.engine.outcomes = [fake.TranscribeError("input too long")]
        with self.assertRaisesRegex(fake.TranscribeError, "input too long"):
            self.backend().transcribe(self.wav(3))


class ModelTest(BackendCase):
    def test_the_engine_named_is_the_model_files_name_without_its_extension(self):
        """ENG-8: ``sessions.model`` takes ``backend.name``, which names the file loaded."""
        self.engine.outcomes = [fake.result(), fake.result()]
        backend = self.backend()
        backend.transcribe(self.wav(1))
        self.assertEqual(backend.name, "parakeet-ultra-Q8_0")
        self.found = self.dir / "a-later-build.gguf"
        other = self.backend()
        other.transcribe(self.wav(1))
        self.assertEqual((other.name, self.engine.opened[-1]), ("a-later-build", str(self.found)))

    def test_available_follows_the_store_so_a_model_installed_later_is_used_without_a_restart(self):
        """MOD-6: with no model the drain claims nothing, and recordings wait."""
        self.found = None
        backend = self.backend()
        self.assertFalse(backend.available())
        self.found = self.model
        self.assertTrue(backend.available())
        self.assertEqual(self.resolved, [(SPEECH_MODEL_ID, self.paths)] * 2)

    def test_with_no_model_installed_a_load_fails_naming_the_model_and_opens_nothing(self):
        self.found = None
        with self.assertRaisesRegex(RuntimeError, SPEECH_MODEL_ID):
            self.backend().load()
        self.assertEqual(self.engine.opened, [])


if __name__ == "__main__":
    unittest.main()
