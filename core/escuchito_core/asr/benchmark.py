"""First-run ASR benchmark policy.

The benchmark only knows the :class:`ASRBackend` seam. Candidate factories
construct a backend, the harness loads it, and each timed sample calls
``transcribe`` with the calibration WAV path. A monotonic clock and hardware
fingerprint provider are injectable so policy tests never run or time a model.

Candidates are ordered from highest to lowest quality. The harness walks that
chain looking for the first candidate that clears the 1.3x realtime selection
gate. If none clears it, the highest-quality candidate in the best observed
non-failing band is returned as a recommendation. Falling below 0.5x or hitting
a RAM failure stops automatic fallback and exposes an explicit three-option
consent state.
"""
from __future__ import annotations

import hashlib
import json
import os
import pickle
import platform
import time
import wave
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Callable, Protocol, Sequence

from ._probe_process import (
    ProbeWatchdogTimeout,
    ProbeWorkerError,
    ProbeWorkerReclaimError,
    _ProcessProbeRunner,
)
from .backend import ASRBackend

SELECTION_GATE = 1.3
MARGINAL_FLOOR = 1.0
PIPELINED_MARGINAL_FLOOR = 0.5
DEFAULT_STAGE_TIMEOUT_SECONDS = 300.0
DEFAULT_RECLAIM_TIMEOUT_SECONDS = 1.0

# These values are localization/state keys. UI copy belongs outside the core.
PIPELINED_MARGINAL_COPY_KEY = (
    "benchmark.pipelined_marginal.finishes_shortly_after"
)
TRY_SMALLER_MODEL_OPTION_KEY = "benchmark.consent.try_smaller_model"
CONTINUE_SLOW_OPTION_KEY = "benchmark.consent.continue_slow"
RETRY_AFTER_FREEING_RAM_OPTION_KEY = "benchmark.consent.retry_after_freeing_ram"
DISABLE_TRANSCRIPTION_OPTION_KEY = "benchmark.consent.disable_transcription"

BELOW_FLOOR_CONSENT_OPTIONS = (
    TRY_SMALLER_MODEL_OPTION_KEY,
    CONTINUE_SLOW_OPTION_KEY,
    DISABLE_TRANSCRIPTION_OPTION_KEY,
)
RAM_FAILURE_CONSENT_OPTIONS = (
    TRY_SMALLER_MODEL_OPTION_KEY,
    RETRY_AFTER_FREEING_RAM_OPTION_KEY,
    DISABLE_TRANSCRIPTION_OPTION_KEY,
)


class BenchmarkBand(str, Enum):
    """FR-29 throughput bands."""

    SUSTAINABLE = "sustainable"
    MARGINAL = "marginal"
    PIPELINED_MARGINAL = "pipelined_marginal"
    BELOW_FLOOR = "below_floor"


class BenchmarkState(str, Enum):
    """Policy state consumed by the application layer."""

    SELECTED = "selected"
    MARGINAL = "marginal"
    PIPELINED_MARGINAL = "pipelined_marginal"
    CONSENT_REQUIRED = "consent_required"


class ProbeFailure(str, Enum):
    RAM = "ram_failure"


@dataclass(frozen=True)
class HardwareFingerprint:
    """Stable hardware traits that affect local inference throughput."""

    system: str
    machine: str
    processor: str
    logical_cpu_count: int | None
    total_ram_bytes: int | None

    @classmethod
    def capture(cls) -> "HardwareFingerprint":
        return cls(
            system=platform.system(),
            machine=platform.machine(),
            processor=platform.processor(),
            logical_cpu_count=os.cpu_count(),
            total_ram_bytes=_total_ram_bytes(),
        )

    def digest(self) -> str:
        payload = json.dumps(
            {
                "logical_cpu_count": self.logical_cpu_count,
                "machine": self.machine,
                "processor": self.processor,
                "system": self.system,
                "total_ram_bytes": self.total_ram_bytes,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()


def _total_ram_bytes() -> int | None:
    """Return physical RAM using stdlib facilities when the platform exposes it."""

    try:
        pages = os.sysconf("SC_PHYS_PAGES")
        page_size = os.sysconf("SC_PAGE_SIZE")
    except (AttributeError, OSError, TypeError, ValueError):
        return None
    if not isinstance(pages, int) or not isinstance(page_size, int):
        return None
    if pages <= 0 or page_size <= 0:
        return None
    return pages * page_size


def hardware_fingerprint() -> str:
    """Capture the current hardware fingerprint as a persistence-safe string."""

    return HardwareFingerprint.capture().digest()


def classify_realtime(realtime_factor: float) -> BenchmarkBand:
    """Map a sustained audio/elapsed ratio to its FR-29 band."""

    if realtime_factor >= SELECTION_GATE:
        return BenchmarkBand.SUSTAINABLE
    if realtime_factor >= MARGINAL_FLOOR:
        return BenchmarkBand.MARGINAL
    if realtime_factor >= PIPELINED_MARGINAL_FLOOR:
        return BenchmarkBand.PIPELINED_MARGINAL
    return BenchmarkBand.BELOW_FLOOR


@dataclass(frozen=True)
class BenchmarkCandidate:
    """One model in a highest-quality-first candidate chain.

    Factories must be pickleable because production probes run in an isolated
    spawn process. The validated payload is cached so process launch performs
    no user-defined factory reduction outside the stage bound.
    """

    key: str
    backend_factory: Callable[[], ASRBackend]
    _backend_factory_payload: bytes = field(
        init=False,
        repr=False,
        compare=False,
    )

    def __post_init__(self) -> None:
        if not self.key:
            raise ValueError("candidate key must not be empty")
        if not callable(self.backend_factory):
            raise TypeError("backend_factory must be callable")
        try:
            payload = pickle.dumps(
                self.backend_factory,
                protocol=pickle.HIGHEST_PROTOCOL,
            )
        except Exception as error:
            raise TypeError(
                f"candidate {self.key!r} backend_factory must be pickleable "
                "for isolated spawn probes"
            ) from error
        object.__setattr__(self, "_backend_factory_payload", payload)


class ProbeRunner(Protocol):
    """Execution seam for one candidate's construction, load, and samples."""

    def __call__(
        self,
        candidate: BenchmarkCandidate,
        wav_path: str | Path,
        samples: int,
        clock: Callable[[], float],
        stage_timeout_seconds: float,
    ) -> float:
        """Return aggregate transcription time or raise a probe failure."""


@dataclass(frozen=True)
class CandidateProbe:
    candidate_key: str
    band: BenchmarkBand
    audio_seconds: float
    elapsed_seconds: float | None
    realtime_factor: float | None
    failure: ProbeFailure | None = None


@dataclass(frozen=True)
class BenchmarkResult:
    """Complete, persistable policy result for one hardware fingerprint."""

    hardware_fingerprint: str
    state: BenchmarkState
    band: BenchmarkBand
    candidate_key: str
    attempts: tuple[CandidateProbe, ...]
    auto_selected: bool
    message_key: str | None = None
    consent_options: tuple[str, ...] = ()
    failure: ProbeFailure | None = None

    @property
    def needs_consent(self) -> bool:
        return self.state is BenchmarkState.CONSENT_REQUIRED


class BenchmarkHarness:
    """Run the first-use top-down probe and apply FR-29 selection policy."""

    def __init__(
        self,
        candidates: Sequence[BenchmarkCandidate],
        *,
        samples: int = 1,
        clock: Callable[[], float] = time.monotonic,
        fingerprint_provider: Callable[[], str | HardwareFingerprint] = (
            hardware_fingerprint
        ),
        stage_timeout_seconds: float = DEFAULT_STAGE_TIMEOUT_SECONDS,
        reclaim_timeout_seconds: float = DEFAULT_RECLAIM_TIMEOUT_SECONDS,
        probe_runner: ProbeRunner | None = None,
    ) -> None:
        if not candidates:
            raise ValueError("candidate chain must not be empty")
        if samples < 1:
            raise ValueError("samples must be at least one")
        keys = [candidate.key for candidate in candidates]
        if len(keys) != len(set(keys)):
            raise ValueError("candidate keys must be unique")
        self.candidates = tuple(candidates)
        self.samples = samples
        self._clock = clock
        self._fingerprint_provider = fingerprint_provider
        if stage_timeout_seconds <= 0:
            raise ValueError("stage timeout must be positive")
        if reclaim_timeout_seconds <= 0:
            raise ValueError("reclaim timeout must be positive")
        self.stage_timeout_seconds = float(stage_timeout_seconds)
        self.reclaim_timeout_seconds = float(reclaim_timeout_seconds)
        self._probe_runner = (
            _ProcessProbeRunner(
                reclaim_timeout_seconds=self.reclaim_timeout_seconds
            )
            if probe_runner is None
            else probe_runner
        )

    def needs_probe(self, previous: BenchmarkResult | None) -> bool:
        """True on first run or whenever the persisted fingerprint changed."""

        if previous is None:
            return True
        return previous.hardware_fingerprint != self._current_fingerprint()

    def run_if_needed(
        self,
        wav_path: str | Path,
        previous: BenchmarkResult | None = None,
        *,
        audio_seconds: float | None = None,
    ) -> BenchmarkResult:
        """Return a valid cached result or probe after first run/fingerprint change."""

        current = self._current_fingerprint()
        if previous is not None and previous.hardware_fingerprint == current:
            return previous
        return self.run(wav_path, audio_seconds=audio_seconds, fingerprint=current)

    def run(
        self,
        wav_path: str | Path,
        *,
        audio_seconds: float | None = None,
        fingerprint: str | None = None,
    ) -> BenchmarkResult:
        """Probe candidates from highest to lowest quality."""

        duration = (
            _wav_duration_seconds(wav_path)
            if audio_seconds is None
            else float(audio_seconds)
        )
        if duration <= 0:
            raise ValueError("calibration audio duration must be positive")
        fingerprint = fingerprint or self._current_fingerprint()

        attempts: list[CandidateProbe] = []
        fallbacks: dict[BenchmarkBand, CandidateProbe] = {}
        ram_failure: CandidateProbe | None = None
        for candidate in self.candidates:
            attempt = self._probe_candidate(candidate, wav_path, duration)
            attempts.append(attempt)

            if attempt.failure is ProbeFailure.RAM:
                ram_failure = ram_failure or attempt
                continue
            if ram_failure is not None:
                return self._consent_result(
                    fingerprint,
                    ram_failure,
                    attempts,
                    RAM_FAILURE_CONSENT_OPTIONS,
                )
            if attempt.band is BenchmarkBand.BELOW_FLOOR:
                return self._consent_result(
                    fingerprint,
                    attempt,
                    attempts,
                    BELOW_FLOOR_CONSENT_OPTIONS,
                )
            if attempt.band is BenchmarkBand.SUSTAINABLE:
                return BenchmarkResult(
                    hardware_fingerprint=fingerprint,
                    state=BenchmarkState.SELECTED,
                    band=attempt.band,
                    candidate_key=attempt.candidate_key,
                    attempts=tuple(attempts),
                    auto_selected=True,
                )
            fallbacks.setdefault(attempt.band, attempt)

        if ram_failure is not None:
            return self._consent_result(
                fingerprint,
                ram_failure,
                attempts,
                RAM_FAILURE_CONSENT_OPTIONS,
            )
        if BenchmarkBand.MARGINAL in fallbacks:
            choice = fallbacks[BenchmarkBand.MARGINAL]
            state = BenchmarkState.MARGINAL
            message_key = None
        else:
            choice = fallbacks[BenchmarkBand.PIPELINED_MARGINAL]
            state = BenchmarkState.PIPELINED_MARGINAL
            message_key = PIPELINED_MARGINAL_COPY_KEY
        return BenchmarkResult(
            hardware_fingerprint=fingerprint,
            state=state,
            band=choice.band,
            candidate_key=choice.candidate_key,
            attempts=tuple(attempts),
            auto_selected=False,
            message_key=message_key,
        )

    def _current_fingerprint(self) -> str:
        value = self._fingerprint_provider()
        if isinstance(value, HardwareFingerprint):
            return value.digest()
        value = str(value)
        if not value:
            raise ValueError("hardware fingerprint must not be empty")
        return value

    def _probe_candidate(
        self,
        candidate: BenchmarkCandidate,
        wav_path: str | Path,
        audio_seconds: float,
    ) -> CandidateProbe:
        try:
            elapsed = self._probe_runner(
                candidate,
                wav_path,
                self.samples,
                self._clock,
                self.stage_timeout_seconds,
            )
        except (MemoryError, ProbeWorkerError) as error:
            if isinstance(error, ProbeWorkerError) and not error.ram_failure:
                raise
            return CandidateProbe(
                candidate_key=candidate.key,
                band=BenchmarkBand.BELOW_FLOOR,
                audio_seconds=audio_seconds * self.samples,
                elapsed_seconds=None,
                realtime_factor=None,
                failure=ProbeFailure.RAM,
            )

        total_audio = audio_seconds * self.samples
        realtime_factor = float("inf") if elapsed == 0 else total_audio / elapsed
        return CandidateProbe(
            candidate_key=candidate.key,
            band=classify_realtime(realtime_factor),
            audio_seconds=total_audio,
            elapsed_seconds=elapsed,
            realtime_factor=realtime_factor,
        )

    @staticmethod
    def _consent_result(
        fingerprint: str,
        attempt: CandidateProbe,
        attempts: list[CandidateProbe],
        options: tuple[str, str, str],
    ) -> BenchmarkResult:
        return BenchmarkResult(
            hardware_fingerprint=fingerprint,
            state=BenchmarkState.CONSENT_REQUIRED,
            band=BenchmarkBand.BELOW_FLOOR,
            candidate_key=attempt.candidate_key,
            attempts=tuple(attempts),
            auto_selected=False,
            consent_options=options,
            failure=attempt.failure,
        )


def _wav_duration_seconds(wav_path: str | Path) -> float:
    path = Path(wav_path)
    with wave.open(str(path), "rb") as wav_file:
        frame_rate = wav_file.getframerate()
        if frame_rate <= 0:
            raise ValueError(f"{path}: WAV frame rate must be positive")
        return wav_file.getnframes() / frame_rate
