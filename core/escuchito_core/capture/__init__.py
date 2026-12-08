"""Capture sources for the daemon (plan tasks 13, 19-25).

Each source (mic, Omi BLE, file ingest) produces 16 kHz mono PCM16 staged as a
WAV that the ASR path consumes. Live device I/O is kept behind a seam so the DSP
path (downmix + anti-aliased resample + WAV staging) is unit-testable with no
audio hardware present.

The Omi BLE source, Opus container, and decoder (task 19) are a wholesale port
from omi-scribe V1 with zero behaviour change: the V1 protocol, capture.source,
capture.omi_ble, audio.opus_container, and audio.opus_decoder modules are rehomed
under this package unchanged except for their intra-package import paths. The BLE
framing, priming, era/reconnect logic, container format, and libopus decode path
are byte-for-byte identical to V1.
"""
