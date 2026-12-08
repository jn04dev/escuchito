# Escuchito v1.1 Multi-Device Setup Guide

Escuchito imports recordings locally with zero cloud accounts, zero Full Disk Access prompts, and zero modifications to files on your hardware recorders.

## 1. USB Mass-Storage Voice Recorders

Supported out of the box (nested folders, flat root, LPCM WAV, 24/32-bit float WAV, MP3, M4A, FLAC, Opus, Ogg, AIFF):

- **DJI Mic 2 Transmitter (standalone):** USB-C mass storage, flat root folder, 24/32-bit float 48 kHz WAV.
- **Sony ICD-TX660 / ICD-UX570:** USB-C / USB-A mass storage, nested `REC_FILE/FOLDER01/` folders, LPCM WAV and MP3.
- **Zoom H1essential:** USB-C card reader mode, date-based subfolders, 32-bit float WAV.
- **Rode Wireless Pro:** USB-C mass storage, flat root folder, 32-bit float WAV.
- **OM System (Olympus) WS-882 / WS-883:** USB-A mass storage, folder banks, WAV and MP3.
- **Philips VoiceTracer (DVT4115 / DVT6115):** USB-C mass storage, date folders, WAV and MP3.

### Setup steps

1. Connect your recorder to your Mac so it appears under `/Volumes/`.
2. Open **Settings -> Files -> USB voice recorders** and click **Add USB recorder…**.
3. Pick the volume root (or a subfolder such as `REC_FILE`). Escuchito records its stable macOS **volume UUID** and never scans any unregistered USB drive.
4. Each time you plug in that recorder, Escuchito copies new audio files read-only, verifies SHA-256 content hashes (skipping duplicates), tags transcript frontmatter with `device` and `source_detail` (for example `usb:Sony ICD-TX660`), and shows a toast when it is safe to eject (with an optional **Eject** button). Escuchito never modifies or deletes files on your recorder.

## 2. Apple Watch & iPhone (iCloud Drive + Shortcuts, Zero Full Disk Access)

Escuchito never asks for macOS Full Disk Access to read Apple's protected Voice Memos container. Instead, pair an iCloud Drive watched folder with two native Apple Shortcuts:

1. Create a folder named `Escuchito Inbox` inside **iCloud Drive**.
2. In Escuchito, open **Settings -> Files -> Apple Watch & iPhone (iCloud Drive)** and click **Connect iCloud Drive folder…**, choosing `iCloud Drive/Escuchito Inbox`.
3. Create either or both shortcuts in the Apple **Shortcuts** app:

### Shortcut A: "Record to Escuchito" (Apple Watch Complication / iPhone Action Button)

1. Add **Record Audio** (Audio Quality: Normal `.m4a`, Finish Recording: On Tap).
2. Add **Save File** with **Ask Where to Save** turned **OFF**, destination `iCloud Drive/Escuchito Inbox`.
3. In Shortcut Details, turn on **Show on Apple Watch** (or bind it to your iPhone Action Button).

### Shortcut B: "Send Voice Memo to Escuchito" (Voice Memos Share Sheet)

1. In Shortcut Details, turn on **Show in Share Sheet** and accept **Audio** / **Media**.
2. Add **Save File** taking **Shortcut Input**, with **Ask Where to Save** turned **OFF**, destination `iCloud Drive/Escuchito Inbox`.
3. In Voice Memos on iPhone or Mac, tap **Share -> Send Voice Memo to Escuchito**.

Escuchito automatically skips `.icloud` placeholder files until iCloud completes syncing and tags published transcripts with `source_detail: "icloud:Escuchito Inbox"`.

## 3. Plaud Note / NotePin / Note Pro (Zero-Code Watch Folder Bridge)

Escuchito intentionally does not store Plaud account credentials or run Plaud BLE decryption inside the app. Plaud owners can use a zero-code Watch Folder bridge today:

1. Install and run `plaude-archiver` on your Mac.
2. Set `plaude-archiver`'s output directory to a folder added under **Settings -> Files -> Watched folders** in Escuchito.
3. Every exported recording (`.ogg`, `.mp3`, `.wav`, `.m4a`) is imported, transcribed, diarized, and tagged automatically.

## 4. Omi DevKit 2, OpenGlass & Multi-Pendant Switcher

- **Omi CV 1 (firmware `3.0.19`):** Full live BLE capture plus fail-closed on-device storage sync.
- **Omi DevKit 2 & OpenGlass:** Live BLE capture works cleanly out of the box. Destructive on-device storage commands stay strictly fail-closed (`Omi CV 1` + `3.0.19` only), and Settings displays *"Live capture ready (on-device storage sync not enabled for this model/firmware)"*.
- **Buttonless confirmation:** When a wearable does not expose `BUTTON_CHAR`, Escuchito offers explicit UI confirmation (*"Confirm this live-only device"*).
- **Multi-Pendant Switcher:** Pairing a second wearable remembers both units (with their nicknames and adapter IDs). Open **Settings -> Pendant -> Paired wearables** to switch your active wearable without wiping another unit's pairing. Only one wearable records at a time.

## 5. Factory-Reset Limitless Pendant (BLE Flash-Drain)

Escuchito includes a zero-dependency BLE flash-drain adapter (`632de001-604c-446b-a80f-7963e950f3fb`, TX `...e002`, RX `...e003`) that reassembles protobuf WAL audio pages into standard `.opus` files handed directly to `WatchIngest` (`source='file'`, `source_detail='ble:limitless'`).

1. Perform a physical factory reset on the Pendant to clear any prior phone bond: unplug from charger -> press-and-release -> press-and-hold until the purple LED turns off -> release -> solid blue LED.
2. Pair it in **Settings -> Pendant** using explicit UI confirmation.
3. Escuchito drains stored flash pages non-destructively (no automatic flash wipe).

> **Hardware Verification Notice:** Physical hardware verification on a factory-reset Limitless Pendant is required before relying on live Limitless flash-drain for critical recordings.
