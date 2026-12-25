"""Capture sources for the daemon (plan tasks 13, 19-25).

Each source (mic, Omi BLE, file ingest) produces 16 kHz mono PCM16 staged as a
WAV that the ASR path consumes. Live device I/O is kept behind a seam so the DSP
path (downmix + anti-aliased resample + WAV staging) is unit-testable with no
audio hardware present.

The BLE framing (``protocol``), Opus container and decoder (task 19) are ported from
omi-scribe V1. The Omi link itself is ``omi_link.BleakOmiLink``, driven by
``standby.StandbyManager``, which owns the first-frame check and reconnects.
"""
