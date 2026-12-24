"""A stand-in for the ``sounddevice`` module, so tests run the real ``MicCaptureSource``,
resampler and WAV writer at any device rate, with no audio device."""
import contextlib
import sys
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np


class FakeSoundDevice:
    """One input device at ``rate``. Audio lands only when the test calls ``deliver``."""

    def __init__(self, rate):
        self.rate = rate
        self.streams = []
        self.refreshes = 0
        self.fail_open = False
        self.fail_stop = False

    def installed(self):
        @contextlib.contextmanager
        def context():
            with patch.dict(sys.modules, {"sounddevice": self.module()}):
                yield self
        return context()

    def module(self):
        def refresh():
            self.refreshes += 1

        return SimpleNamespace(
            query_devices=lambda device, kind: {"default_samplerate": float(self.rate)},
            InputStream=self._open,
            _terminate=lambda: None,
            _initialize=refresh,
        )

    def _open(self, *, callback, **_options):
        if self.fail_open:
            raise OSError("no such device")
        stream = _Stream(self, callback)
        self.streams.append(stream)
        return stream

    def deliver(self, seconds):
        """Hand ``seconds`` of audio to the newest stream, in blocks of at most one second."""
        left = int(seconds * self.rate)
        while left:
            frames = min(left, self.rate)
            block = np.full((frames, 1), 0.1, dtype=np.float32)
            self.streams[-1].callback(block, frames, None, None)
            left -= frames


class _Stream:
    def __init__(self, owner, callback):
        self._owner, self.callback = owner, callback
        self.open = True

    def start(self):
        pass

    def stop(self):
        if self._owner.fail_stop:
            raise OSError("the device is gone")

    def close(self):
        self.open = False
