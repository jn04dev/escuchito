"""SPK-14 step 1 and SPK-15: a recording's kept audio, its pieces, and the pipeline.

``SessionAudio`` decodes a recording's kept ``.m4a`` files (SPK-15: the step, its retries
and the suggestions all hear the kept format) into one 16 kHz mono WAV in the step's
temporary folder, segment after segment, and maps times in that audio back to the
session clock the transcript lines use: segment ``i`` starts at the sum of the lengths of
the segments before it, failed ones included (``pipeline.transcript_render.rebase``).
The caller removes the folder when the step ends.

``SpeakerModels`` holds the speaker models of a job, released together and found only
through ``models.store.resolve`` (plan 6.2, W15): what labels a piece, and 3D-Speaker CAM++
for ``vec``, which embeds audio for the voiceprints of step 2. ``diarize`` labels one piece
by itself with Nemotron 3 (``labeller``) when that model is installed; otherwise with the
``sherpa-onnx`` pipeline (the pyannote segmentation 3.0 model and a CAM++ of its own) at
SPK-14's values, clustering at the threshold ``load`` was given (the setting
``speaker_threshold``, read by the job before each claim). ``crowd`` labels a piece with
the pipeline where Nemotron 3 has no speaker number left. ``sherpa_onnx`` and
``transcribe_cpp`` are imported only when a claimed job loads the models, so a worker with
no speaker job never pays for them, and a crash in their native code is a crash in the job,
which the next start counts (SPK-1). ``installed``, before the claim, only finds
``sherpa_onnx`` (``_runtime_found``).
"""
from __future__ import annotations

import importlib.util
import logging
import subprocess
import sys
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional, Sequence

import numpy as np

from . import constants, labeller

log = logging.getLogger(__name__)

RATE = constants.SAMPLE_RATE
AFCONVERT = "/usr/bin/afconvert"
# The kept file decoded back to what the models take, as #17 did (``spk_kept_convert.sh``).
DECODE_ARGS = ("-f", "WAVE", "-d", f"LEI16@{RATE}", "-c", "1")
DECODE_TIMEOUT_S = 900
_COPY_FRAMES = 1 << 20


@dataclass(frozen=True)
class SegmentAudio:
    """One transcribed segment whose audio is kept: where it sits on the session clock."""

    segment_id: int
    base_s: float      # its start on the session clock
    length_s: float    # its length on the session clock
    kept_path: Path


@dataclass(frozen=True)
class _Part:
    segment: SegmentAudio
    start: int    # its first frame in the decoded audio
    frames: int


def afconvert(args: Sequence[str], timeout: float) -> None:
    """Run macOS's own converter; a failure raises with its message."""
    done = subprocess.run([AFCONVERT, *args], capture_output=True, text=True, timeout=timeout)
    if done.returncode != 0:
        raise RuntimeError(f"afconvert failed ({done.returncode}): {done.stderr.strip()[-500:]}")


class SessionAudio:
    """A recording's kept audio as one decoded WAV (see the module docstring)."""

    def __init__(self, wav_path: Path, parts: Sequence[_Part]):
        self.wav_path = Path(wav_path)
        self._parts = list(parts)
        self.frames = sum(p.frames for p in self._parts)

    @classmethod
    def decode(cls, segments: Sequence[SegmentAudio], folder: Path) -> "SessionAudio":
        """Decode each segment's kept file into ``folder/session.wav``, in order. ``folder``
        is one the caller made new for this (the job through ``clips.own_folder``): it is
        not made here, so a folder that is not there fails rather than being made anew."""
        out_path, one = folder / "session.wav", folder / "segment.wav"
        parts, at = [], 0
        with wave.open(str(out_path), "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(RATE)
            for seg in segments:
                afconvert([*DECODE_ARGS, str(seg.kept_path), str(one)], DECODE_TIMEOUT_S)
                with wave.open(str(one), "rb") as w:
                    if (w.getnchannels(), w.getsampwidth(), w.getframerate()) != (1, 2, RATE):
                        raise RuntimeError(f"segment {seg.segment_id}: decoded to an unexpected format")
                    frames = w.getnframes()
                    while chunk := w.readframes(_COPY_FRAMES):
                        out.writeframes(chunk)
                one.unlink()
                parts.append(_Part(seg, at, frames))
                at += frames
        return cls(out_path, parts)

    @property
    def seconds(self) -> float:
        return self.frames / RATE

    def read(self, start_s: float, seconds: float) -> np.ndarray:
        """float32 samples in [-1, 1] from ``start_s``, at most ``seconds`` of them."""
        with wave.open(str(self.wav_path), "rb") as w:
            w.setpos(max(0, min(int(start_s * RATE), self.frames)))
            raw = w.readframes(int(seconds * RATE))
        return np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0

    def pieces(self, piece_s: float) -> Iterator[tuple]:
        """``(offset_s, samples)`` for each fixed stretch of ``piece_s``, no overlap, one
        held in memory at a time (SPK-14 step 1: not cut at a pause)."""
        step = int(piece_s * RATE)
        for begin in range(0, self.frames, step):
            yield begin / RATE, self.read(begin / RATE, min(step, self.frames - begin) / RATE)

    def speech(self, chosen: Sequence) -> list:
        """The samples of ``voiceprints.plan``'s ``(segment, offset_s, seconds)``."""
        start = {p.segment.segment_id: p.start / RATE for p in self._parts}
        return [self.read(start[seg.segment_id] + offset, seconds) for seg, offset, seconds in chosen]

    def split(self, start_s: float, end_s: float) -> list:
        """The parts of a stretch of the decoded audio that are on the session clock, cut
        where one segment ends and the next begins: two turns that only touch because
        their segments were joined stay two."""
        out = []
        for p in self._parts:
            a, b = max(start_s, p.start / RATE), min(end_s, _placed_end(p))
            if b > a:
                out.append((a, b))
        return out

    def segment_span(self, t: float) -> tuple:
        """``(start_s, end_s)`` in the decoded audio of the segment that holds ``t``, up to
        where its audio is on the session clock."""
        for p in self._parts:
            if t < (p.start + p.frames) / RATE or p is self._parts[-1]:
                return p.start / RATE, max(p.start / RATE, _placed_end(p))
        return 0.0, 0.0

    def to_session(self, start_s: float, end_s: float) -> list:
        """A stretch of the decoded audio on the session clock, split where it crosses
        from one segment into the next (the segments need not touch on that clock)."""
        out = []
        for p in self._parts:
            lo, hi = p.start / RATE, (p.start + p.frames) / RATE
            a, b = max(start_s, lo), min(end_s, hi)
            if b <= a:
                continue
            top = p.segment.base_s + p.segment.length_s
            s = min(p.segment.base_s + (a - lo), top)
            e = min(p.segment.base_s + (b - lo), top)
            if e > s:
                out.append((round(s, 3), round(e, 3)))
        return out


def _placed_end(p: _Part) -> float:
    """Where part ``p``'s audio on the session clock ends, in the decoded audio. A segment
    finalised after a crash can decode longer than the length its transcript was placed
    with; what lies past that length is on no clock a turn or a clip can use."""
    return min(p.start + p.frames, p.start + p.segment.length_s * RATE) / RATE


def _runtime_found() -> bool:
    """Whether ``sherpa_onnx`` is there, found without running any of it: imported already,
    or a finder has its spec (``importlib.util.find_spec`` locates a top-level package
    without executing it)."""
    if "sherpa_onnx" in sys.modules:
        return sys.modules["sherpa_onnx"] is not None
    try:
        return importlib.util.find_spec("sherpa_onnx") is not None
    except Exception:  # noqa: BLE001 - a finder that fails is the install's fault
        return False


class SpeakerModels:
    """The speaker models of SPK-14, loaded and released together."""

    model_id = constants.VOICEPRINT_MODEL_ID

    def __init__(self) -> None:
        self._labeller = None   # Nemotron 3, when it is what labels the pieces
        self._pipeline = None   # the sherpa-onnx pipeline: without the labeller, or for a crowd
        self._embedder = None
        self._threshold = None   # the clustering threshold the pipeline is built with
        self._files = None   # ``(segmentation, voiceprint)`` of the models loaded
        self._no_runtime = False   # ``sherpa_onnx`` was not found last ("not installed" logged)
        self._import_failed = False   # its import raised: no job loads it in this process again
        self._labeller_failed = None   # the labeller's file that did not load: the pipeline labels
        self._found = None   # ``(paths, files)`` of a passed ``installed`` check, for the next ``load``

    @property
    def loaded(self) -> bool:
        return self._embedder is not None

    @staticmethod
    def _resolve(paths) -> tuple:
        from ..models import store
        return (store.resolve(constants.SEGMENTATION_MODEL_ID, paths),
                store.resolve(constants.VOICEPRINT_MODEL_ID, paths))

    @staticmethod
    def _resolve_labeller(paths) -> Optional[Path]:
        from ..models import store
        return store.resolve(constants.DIARIZATION_MODEL_ID, paths)

    def _files_found(self, paths) -> Optional[tuple]:
        """``(labeller, segmentation, voiceprint)``, or None without what a job needs: the
        voiceprint model, and one of the two that label a piece. A labeller that did not
        load is left out until the worker restarts or its file is another."""
        segmentation, voiceprint = self._resolve(paths)
        main = self._resolve_labeller(paths)
        if main is not None and main == self._labeller_failed:
            main = None
        if voiceprint is None or (main is None and segmentation is None):
            return None
        return main, segmentation, voiceprint

    def installed(self, paths) -> bool:
        """What a job needs is installed and passes its check (``models.store.resolve``):
        the voiceprint model, and Nemotron 3 or the pyannote segmentation model; and
        ``sherpa_onnx``, which every job uses, is there. Asked before the job's claim, so the
        runtime is found, never run: its import loads native code, and a crash there before
        the claim would be counted by no start (SPK-1). A runtime that is not there is a
        fault of the install, not of a recording: the queue waits for it, as for a missing
        model, and it is logged once. So does one whose import raised in an earlier job
        (``load``), until the worker restarts: a flag read, no native code, so no tick
        claims, writes or logs again for it (ruling R34-3). The files found go to the
        ``load`` that follows (once), so a job finds each model once."""
        self._found = None
        files = self._files_found(paths)
        if files is None:
            return False
        if self._import_failed:
            return False   # logged, with its traceback, when the import raised
        if not _runtime_found():
            self._runtime_fault("speakers: sherpa_onnx is not installed; no labelling job starts "
                                "until it is")
            return False
        self._found = (paths, files)
        return True

    def _runtime_fault(self, message: str) -> None:
        """Note that the runtime is not installed, logged once until it imports."""
        if not self._no_runtime:
            log.warning(message)
        self._no_runtime = True

    def load(self, paths, threshold: float) -> bool:
        """Load what labels a piece and the voiceprint model, the pipeline clustering at
        ``threshold`` (the setting ``speaker_threshold``, read by the job before it claims);
        False (nothing loaded) when either is not installed, or when ``sherpa_onnx`` raises
        as it is imported: a fault of the install, not of the recording, logged once with its
        traceback; the job puts the recording back uncounted, and ``installed`` holds the
        queue until the worker restarts (a working runtime comes only with an app update,
        which restarts it; no import is tried again in this process). Called inside the
        claimed job, so an import that ends the process is a crash the next start counts.
        Loaded at another threshold, they are built again. The files of the ``installed``
        check just before are used, else found now.

        When Nemotron 3 raises as it loads and the pipeline's model is there, the pipeline
        labels instead, until the worker restarts: logged once, with its traceback."""
        if self.loaded and threshold == self._threshold:
            return True
        found = self._found
        self.release()
        files = found[1] if found is not None and found[0] is paths else self._files_found(paths)
        if files is None:
            return False
        try:
            import sherpa_onnx
        except Exception:  # noqa: BLE001 - any failure to import is the install's
            self._import_failed = True
            log.warning("speakers: sherpa_onnx does not import; labelling waits until the "
                        "worker restarts", exc_info=True)
            return False
        self._no_runtime = False
        main, segmentation, voiceprint = files
        self._files, self._threshold = (segmentation, voiceprint), threshold
        # A holder half loaded would say it is loaded and fail every later job until it is
        # released: what was built goes when a later part raises.
        try:
            if main is not None:
                self._labeller = self._load_labeller(main, segmentation is not None)
            if self._labeller is None:
                self._pipeline = self._load_pipeline()
            embedding = self._embedding(sherpa_onnx)
            if not embedding.validate():
                raise RuntimeError("the voiceprint model does not make a valid sherpa-onnx configuration")
            self._embedder = sherpa_onnx.SpeakerEmbeddingExtractor(embedding)
        except BaseException:
            self.release()
            raise
        return True

    def _load_labeller(self, path: Path, backup: bool) -> Optional[labeller.Labeller]:
        try:
            return labeller.Labeller(path)
        except Exception:  # noqa: BLE001 - the pipeline can still label
            if not backup:
                raise
            self._labeller_failed = path
            log.warning("speakers: Nemotron 3 does not load; the sherpa-onnx pipeline labels "
                        "until the worker restarts", exc_info=True)
            return None

    def _embedding(self, sherpa_onnx):
        return sherpa_onnx.SpeakerEmbeddingExtractorConfig(
            model=str(self._files[1]), num_threads=constants.NUM_THREADS)

    def _load_pipeline(self):
        import sherpa_onnx
        config = sherpa_onnx.OfflineSpeakerDiarizationConfig(
            segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
                pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(
                    model=str(self._files[0]), window_shift_ratio=constants.SEGMENTATION_WINDOW_SHIFT),
                num_threads=constants.NUM_THREADS),
            embedding=self._embedding(sherpa_onnx),
            clustering=sherpa_onnx.FastClusteringConfig(num_clusters=constants.NUM_CLUSTERS,
                                                        threshold=self._threshold),
            min_duration_on=constants.MIN_DURATION_ON, min_duration_off=constants.MIN_DURATION_OFF)
        if not config.validate():
            raise RuntimeError("the speaker models do not make a valid sherpa-onnx configuration")
        return sherpa_onnx.OfflineSpeakerDiarization(config)

    def release(self) -> None:
        """Drop the models, so their memory goes back (SPK-14, as ENG-6 for speech)."""
        self._found = None
        self._pipeline = None
        self._embedder = None
        self._threshold = None
        self._files = None
        held, self._labeller = self._labeller, None
        if held is not None:
            held.close()

    def diarize(self, pcm: np.ndarray) -> list:
        """``(start_s, end_s, speaker)`` for one piece, in the piece's own seconds."""
        if self._labeller is not None:
            return self._labeller.run(pcm)
        return self._cluster(pcm)

    @property
    def main(self) -> bool:
        """Whether ``diarize`` answers with Nemotron 3, not with the pipeline."""
        return self._labeller is not None

    def crowd(self, pcm: np.ndarray, turns: Sequence) -> Optional[list]:
        """The pipeline's turns for a piece whose ``turns``, from ``diarize``, use every
        speaker number Nemotron 3 has, so that people past its eighth can be found; None
        when they do not, or when the pipeline's model is not installed. The pipeline is
        loaded for the first such piece and released with the rest."""
        if self._labeller is None or not labeller.is_full(turns) or self._files[0] is None:
            return None
        if self._pipeline is None:
            self._pipeline = self._load_pipeline()
        return self._cluster(pcm)

    def _cluster(self, pcm: np.ndarray) -> list:
        result = self._pipeline.process(np.ascontiguousarray(pcm, dtype=np.float32)).sort_by_start_time()
        return [(float(r.start), float(r.end), int(r.speaker)) for r in result]

    def vec(self, samples: np.ndarray) -> np.ndarray:
        """The unit-length embedding of ``samples`` (16 kHz mono float32)."""
        stream = self._embedder.create_stream()
        stream.accept_waveform(RATE, np.ascontiguousarray(samples, dtype=np.float32))
        stream.input_finished()
        v = np.array(self._embedder.compute(stream), dtype=np.float32)
        return v / (np.linalg.norm(v) + 1e-12)
