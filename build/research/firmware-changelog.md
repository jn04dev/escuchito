# Firmware Memo: Omi CV1 3.0.19 vs 3.0.20 (storage scope) + upgrade recommendation

Task 62. Feeds the V2 storage threat model (SPC FR-55/56/57, Risk #12, decision D11). Author: Opus research worker, 2026-07-21.

**Recommendation in one line: STAY PINNED at 3.0.19. Do not reopen D11. 3.0.20 is a wholesale storage-subsystem rewrite that (a) is not installable on the owner's version-ratcheted unit, (b) replaces the file-list drain protocol Escuchito speaks with an incompatible byte-sequence ring protocol, and (c) fixes nothing that FR-55/56 has not already contained and hardware-verified host-side. No OD entry is drafted (no upgrade recommended).**

## 1. What the local ref contains + method

- Ref repo: a local blob:none checkout of `BasedHardware/omi.git` (`omi-firmware-ref`).
- Tags present locally: `Omi_CV1_v3.0.19` (b3955bb, dated 2026-05-08). `3.0.20` was NOT present locally.
- Network WAS available. I fetched the `Omi_CV1_v3.0.20` tag from origin: `aa1133c`, dated 2026-07-12. Both tags now resolve, so the diff below is a real source-to-source comparison, not an inference.
- Method: `git diff` of the two tags scoped to `omi/firmware/omi/`, plus per-file `git show TAG:path` for `sd_card.c`, `storage.c`, `transport.c`; commit-log walk of the 43 firmware commits between the tags; opcode/constant greps for the specific stock defects named in [[REF - Omi CV1 Firmware Map]].
- Span: 43 firmware-tree commits over 2026-05-08 to 2026-07-12 (585 commits repo-wide; the monorepo diffstat of 4408 files is app/web noise, ignored).

## 2. Storage / LittleFS / GC diff findings

3.0.20 is not a patch to the 3.0.19 storage code. It is a ground-up replacement of both the storage subsystem and the VAD subsystem.

- `sd_card.c`: 2305 lines to 1617, ~2823 lines churned. Model change: from a **file-per-recording** store (discrete rotated audio files, per-file offset, filename cache) to a **single byte-sequence ring / batched-packet** store (`start_seq`/`write_seq`/`read_seq`, `packet_count`, `RAW_BATCH_HEADER_BYTES`).
- `storage.c` (the `30295780` GATT command handler): the drain protocol itself changed. Same service UUID, different command set:

  | Opcode | 3.0.19 (file-list) | 3.0.20 (ring) |
  |---|---|---|
  | 0x10 | `CMD_LIST_FILES` | `CMD_RING_INFO` |
  | 0x11 | `CMD_READ_FILE` | `CMD_RING_READ` |
  | 0x12 | `CMD_DELETE_FILE` | `CMD_RING_ADVANCE` |
  | 0x13 | (n/a) | `CMD_RING_CLEAR` |

  The opcodes **collide with opposite meaning**: an Escuchito client speaking 3.0.19 would send 0x12 to DELETE a drained file and instead trigger RING_ADVANCE. This is silent drain corruption, not a clean failure.
- The stock defects the firmware map documents (100-filename cache truncated-before-sort; 50-files-per-LIST with no paging, `STORAGE_LIST_MAX_FILES_PER_RESPONSE 50`; count-before-bytes ceiling; 30-min wall-clock rotation at ~48 files/day) are all properties of the 3.0.19 file-list model. They are gone in 3.0.20 by construction, because the model that hosts them no longer exists, not because they were individually fixed.
- Genuine durability hardening also landed: drain-on-idle-power-off, guard the power-request queue put, mount-directly-on-wake-race (b49faed), park SD chip-select low during sleep (b5c2722), power SD NAND off during AAD sleep and remount on mic wake (1821c04), reserve 2 TX buffers for control notifs (498f182). VAD: `aad.c` deleted, `t5838_aad.c` added; software amplitude VAD removed in favour of T5838 hardware AAD integrated into `mic.c` (27f41e8).
- Version gate: commit 50b868a bumps DIS FW rev to 3.0.20 with the note "app gates sync on >=3.0.20". The official app itself branches its sync path on firmware rev, confirming the storage protocol boundary is intentional and hard, not incidental.

## 3. Changelog / issues scan

Network WAS available. Basis is the upstream git history between the two tags (43 firmware commits, read directly), which is the authoritative changelog. I did not scrape the GitHub Issues UI; the commit log is ground truth and the issue tracker would be secondary. Theme of the window: BLE-sync reliability under -ENOMEM/-EAGAIN, SD power/leakage during AAD sleep, and the file-list-to-ring migration. No commit in the window walks back the ring migration or restores the file-list protocol.

## 4. Recommendation + reasoning

STAY PINNED at 3.0.19. The bar for reopening D11 is high and 3.0.20 clears none of it:

1. **Not installable on the owner's unit.** Per SPC A-4 note and Risk #12: the unit is version-ratcheted (MCUboot image 10.0.1+0, map says 10.0.3 after the 2026-07-18 reflash) with `MCUBOOT_DOWNGRADE_PREVENTION=y`. Official Omi images ship `0.0.0+0` and are permanently rejected, so an official 3.0.20 OTA is physically impossible on this unit. The only route to 3.0.20 content is a self-built image from the tag with the sign version bumped above the running version, flashed over the one-way BLE SMP door with no revert target and SWD pad exposure unverified. That is the full Risk #12 one-way-door exposure for a storage change we do not need.
2. **It breaks the drain we already built.** Adopting 3.0.20 forces a rewrite of Escuchito's host-side drain against the ring protocol (RING_INFO/READ/ADVANCE/CLEAR plus sequence arithmetic) and, because a fleet is mixed, era-branching in the client. That is precisely the fragmentation the pinned-firmware policy exists to prevent.
3. **The host side already contains the defects, and it is hardware-verified.** FR-55 (persistent standby link as primary device-side recording suppressor) held on-device flash exactly flat on hardware (task-9 probe, 2026-07-20). FR-56 (non-starvable concurrent drain, file-count pressure axis, timeout-means-degraded, reformat-precision, never-100% invariant) is built against the 3.0.19 file-list model and is proven. The firmware fix is redundant to work already done.
4. **Asymmetric risk.** Downside of staying pinned: none new (containment is done). Downside of upgrading: a possible bricked reference unit with no SWD-verified recovery, plus a mandatory second drain implementation, to buy a storage cleanup the host layer already delivers.

The justification for the pin shifts, as the 2026-07-18 FR-57 note already records, from "cannot upgrade" to "choose not to". 3.0.20 makes the storage rewrite real and attractive on paper; the specific-unit constraints and the sunk, verified host-side containment make it the wrong trade.

## 5. Pilot-device era answer

Pilot devices SHIP AND STAY ON stock 3.0.19-era firmware, one firmware target for the whole pilot.

- The FR-8 era probe (claim-time + drain-time) already refuses unsupported eras with a plain-language message. A pilot unit that arrives from the factory on 3.0.20+ speaks the incompatible ring opcodes and is correctly refused/quarantined by that probe. That is the designed behaviour, not a regression to fix.
- Do NOT chase 3.0.20 to get the storage rewrite into the pilot: it would force a second, protocol-incompatible drain path into the client while the 3.0.19 host-side containment (FR-55/56/57) is already validated end-to-end.
- Operational caveat: pilot units are ordinary stock (they are NOT version-ratcheted like the owner's reference unit), so they retain the normal official OTA surface and could silently self-upgrade into the ring protocol if paired with the phone app. Enforce A-4 ("no auto-updates once off the phone app") on every pilot unit at onboarding, and let the FR-8 era probe backstop any unit that drifts. If Omi's factory shipping era moves to 3.0.20+ before pilot procurement, that is a distinct decision (support the ring protocol as a new era) and must be specced separately; it does not change the pin on the current reference unit or the current pilot plan.

## 6. Open Decision entry

None. No upgrade is recommended, so no OD is drafted. D11's pin stands unchanged; this memo is the storage-scoped evidence backing it.

---

Ground-truth gap (disclosed): the "app gates sync on >=3.0.20" claim is taken from commit 50b868a's message (author's stated intent) plus the source-confirmed opcode/model change; I did not reverse-engineer the shipped app binary to independently confirm the gate, and I did not build or run the 3.0.20 image. The source-level protocol incompatibility (opcode collision, ring vs file-list) is directly verified from the tags and is sufficient on its own for the recommendation.
