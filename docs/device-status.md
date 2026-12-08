# Device status and configuration

This note describes the current Escuchito surface for the Omi CV1. It documents
implemented behavior; it is not a firmware configuration contract.

## Status row

The top row reports Bluetooth presence, battery, storage used, and the number of
device files. These values come from the claimed device's persisted `meta` rows
and are not fabricated while the device is absent.

- **Bluetooth** is the current presence state. The device must be claimed and
  nearby for live values; an unclaimed or unavailable device is shown as
  unknown/not paired.
- **Battery** is a percentage from the standard battery characteristic.
- **Storage** is used bytes expressed as a percentage of the CV1's 480 MiB
  capacity, with the used MiB shown in the detail text.
- **Files** is the on-device file count. It is a separate pressure signal from
  byte usage because CV1 rotates files on a wall clock.

Each field retains its last successful value with its own timestamp. A field is
stale when it is missing, the link is not connected, its timestamp is older than
60 seconds, or the observation predates the current claim. Missing fields remain
unknown; they are never rendered as zero. See
[`app_service.py`](../core/escuchito_core/app_service.py),
[`device_meta.py`](../core/escuchito_core/capture/device_meta.py), and
[`device_runtime.py`](../core/escuchito_core/capture/device_runtime.py).

## Current configuration

Pairing is shown as a sequence of friendly phases: scanning, connecting,
confirmation-ready, and paired. The physical confirmation is unchanged: after
the button subscription is ready and the prompt buzz has been attempted, tap the
Omi once to confirm; double-tap skips that candidate. **Paired** means the
installation has a durable device identity. **Connected** means that identity is
currently reachable over Bluetooth, so a paired device can temporarily show as
away.

Pairing requires the Omi to be nearby and disconnected from the phone app. Close
or disconnect the Omi phone app before starting pairing; the wearable accepts one
Bluetooth central connection at a time.

The user can choose the capture source (`mic` or `omi`) and the host preference
**Keep device connected while idle** (`standby_enabled`). The latter controls
Escuchito's BLE connection strategy; it does not set a CV1 sleep mode. Language,
model, transcript folder, and audio-retention settings affect the host pipeline.

Escuchito checks the device clock on reconnect and once an hour while connected.
It writes the Mac's time when the clock is unset or differs by more than five
seconds, then verifies the result by reading it back. Checks run between storage
transfers and failed checks retry after one minute. Device details show the last
check and whether it was verified. No firmware update is involved.

Clock correction does not rename existing recordings or back-correct their
timestamps. Before a write, the app invalidates the current connection's clock
offset evidence so old audio cannot inherit a new clock epoch. Already frozen
per-recording evidence stays intact. A new connection measures fresh evidence.

There are currently no supported app controls for CV1 microphone gain, LED
behavior, device sleep timeout, recording mode, or persistent hardware profiles.
Adding one of those controls requires an explicit firmware command definition,
wire-format tests, and validation against the pinned CV1 firmware; a discovered
GATT characteristic alone is insufficient evidence.

The app-local nickname is keyed by the expected device ID, so it follows that
specific paired device rather than the advertised Bluetooth name. Renaming
requires the current expected device ID; submitting a blank nickname clears the
local override and restores the advertised name.

Relevant implementation: [`settings.py`](../core/escuchito_core/settings.py),
[`standby.py`](../core/escuchito_core/capture/standby.py),
[`device_sync/protocol.py`](../core/escuchito_core/capture/device_sync/protocol.py),
and [`rtc.py`](../core/escuchito_core/capture/device_sync/rtc.py).

Live hardware QA is not claimed by this document.

## Manual check and transfer results (11 September 2026)

**Check device** submits `sync_now` to the existing supervisor and Bluetooth
connection. Command acknowledgement only confirms dispatch. The device card
shows the orchestrator's actual result: checking/importing, storage preparing,
failed, completed imports, or a recording still present after READ and awaiting
closure. Disconnected or older-than-60-second results are not presented as fresh.
Automatic reconnect and periodic checks continue independently of the button.
A manual check does not force the firmware to close its current recording.

The main recording desk stays within the window. Recent transcripts, the reader,
and queue contents scroll independently; background status updates retain their
scroll positions. A stopped transcription worker is reported inside Queue.

A production worker crash on 10 September was traced to an unbroken Unicode
heuristic title exceeding the filesystem's filename limit. Title sanitization
now bounds UTF-8 bytes, retaining room for timestamps, collision suffixes and
publication temporary names. Transcript content is unchanged. A real-filesystem
regression test covers long Japanese text and three same-time name collisions.

## Queue activity (11 September 2026)

Queue includes device-side work before any segment exists: checking recordings,
importing with measured bytes received, preparing storage, and waiting for the
Omi to close a recording. The closure explanation stays visible during repeat
transfers. Transfer byte counts are per file, not cumulative or a percentage;
Bluetooth notifications refresh them at most once per second. A disconnected or
stale transfer shows a pending message instead of a live activity indicator.

Captured segments say Waiting to transcribe. Transcribing segments retain their
status, and ended sessions with completed transcription stay visible as
Processing transcript until publication. Worker failure remains visible.
Activity markers respect reduced-motion settings. English and Spanish strings
cover every new state. This changes reporting only, not device closure, clock,
recording retention, or sync policy.

## Unchanged open-file checks

The sync coordinator now remembers the authoritative file listing after an open
recording survives a complete READ. During the same connection, an identical
listing is checked without downloading that recording again. A changed listing
(including file growth or rotation) permits another READ. Reconnect replaces the
cache so timestamps/sizes reused after reboot cannot suppress new audio. This
cache is transient and never serves as evidence for publication or deletion.

Queue keeps Waiting for recording to finish during these metadata-only checks;
Importing appears only when a file is actually selected for transfer. The current
firmware has no exposed close/rotate command: reconnect flushes but does not
close the last file. This fix stops repeated downloads, not that firmware
lifecycle limitation. No explicit DELETE or firmware mutation was added.


## Recorded and imported times

Recent transcripts and the reader distinguish the recording timestamp from the
session's arrival on this Mac. Imported is the immutable session created_at for
offline/device and file imports, not the last edit or transcription completion.
Live recordings show the host capture time. Generic file imports have no verified
recording date and say Recorded time unknown. Omi dates are labelled Recorded
(Omi clock); stored device dates are not retrospectively corrected. Recent order
remains arrival order, and the display title omits the filename date prefix while
actual filenames and transcript contents remain unchanged. This works for
existing records without a database migration.

## Device versions and Settings (22 September 2026, 0.2.2)

The existing Bluetooth owner's connection-time Device Information read is persisted as one `device.info` observation with device address and timestamp. Status exposes firmware and hardware strings only for the current claim and an observation at or after that claim. Missing/malformed/foreign/future observations remain unknown. Reconnecting replaces the entire observation, so an unreadable characteristic cannot inherit an older value. Disconnected devices retain the explicitly dated last connection observation.

The boot-image version is not obtained from Device Information and is displayed as not reported, never guessed from the advertised firmware. Compatible stock 3.0.19-era CV1 devices do not require a custom recovery boot image; newer storage protocols require independent compatibility work.

Settings separates Application, Transcription, Files and storage, and Device. App language controls interface strings and future local summaries, not ASR translation. Language-only and unchanged-setting saves do not restart children and can proceed while capture/transcription is active. Actual changes to capture/transcription settings remain blocked while busy.
