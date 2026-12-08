"""ASR seam and backends (plan task 15; lane L05).

Import the seam types from here. The worker's one way to its backend is
``worker_backend``; ``get_backend`` imports the engine module lazily, so importing this
package pulls no engine's imports (the V10 lazy-timing intent).
"""
from __future__ import annotations

from .backend import (
    ASRBackend,
    Segment,
    TranscriptionResult,
    Word,
    read_wav_pcm16,
)

__all__ = [
    "ASRBackend",
    "Segment",
    "TranscriptionResult",
    "Word",
    "read_wav_pcm16",
    "get_backend",
    "worker_backend",
]


def worker_backend(settings, paths) -> ASRBackend:
    """The worker's backend (plan 6.2): ``transcribe_cpp`` with the catalogue model that
    ``settings.model`` names, found through ``models.store.resolve(settings.model, paths)``.
    ``paths`` is the core's ``config.Paths``. No model is loaded here."""
    return get_backend("transcribe_cpp", model_id=settings.model, paths=paths)


def get_backend(name: str = "transcribe_cpp", *, model_id: str, paths) -> ASRBackend:
    """Return an ASR backend by name. ``transcribe_cpp`` (Parakeet Ultra through
    ``transcribe.cpp``, ENG-1) is the one engine; ``model_id`` is the catalogue id and
    ``paths`` the core's ``config.Paths``, both required here.

    The engine module is imported here, not at package import, so that selecting a
    backend is what triggers its imports."""
    if name == "transcribe_cpp":
        from .transcribe_cpp_backend import TranscribeCppBackend

        return TranscribeCppBackend(model_id, paths)
    raise ValueError(f"unknown ASR backend: {name!r}")
