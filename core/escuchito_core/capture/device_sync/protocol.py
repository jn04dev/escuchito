"""Omi CV1 on-device storage protocol constants (FR-6, multi-file LittleFS era).

Ported VERBATIM from V1 omi_scribe.device_sync.protocol (constants only, no imports,
no behaviour). Reversed from BasedHardware/omi @ abb6fb0b0 and verified on the real
device 2026-07-03 (Omi CV 1, firmware 3.0.19), promoted from
spike/stage3_storage_probe.py. Two BLE services are involved:

  Storage service 30295780-4301-eabd-2904-2849adfeae43
    ...81  write+notify  command sink; ALL responses (status + data) notify here
    ...82  read          16B status: used:u32 LE @0, file_count:u32 LE @4,
                         then free(stub) and flags(stub). Refreshed at most every
                         2 s (storage.c:140-156): a read sooner returns the last values.
  Time-sync (audio) service 19b10000-e8f2-537e-4f6c-d104768a1214
    19b10031  write  host writes u32 epoch to set the RTC (offline captures below
              RTC_MIN_EPOCH are dropped by firmware until time is synced)
    19b10032  read   current device RTC (u32 epoch, LE)

Command byte 0, args big-endian:
  0x10 LIST_FILES                     -> [count:u8] + count*([ts:u32 BE][size:u32 BE])
  0x11 READ_FILE [idx:u8][off:u32 BE] -> per-notify [file_ts:u32 BE][440B block];
                                          EOF_MARKER = single 0x64 byte.
                                          !! AUTO-DELETES the file on completed read !!
  0x12 DELETE_FILE [idx:u8]           -> unlink; firmware refreshes its list cache
                                          after each delete, so indices SHIFT.
  0x03 STOP_SYNC                      -> abort current READ, persist offset, no delete.

Era detection (FR-6): a bare 1-byte status notify is the multi-file era; a 2-byte
typed ack ([0x01, xx]) is the older ring-buffer era whose framing differs. The era
is derived from the ack byte-length, never from the DIS firmware-version string.
"""

# -- Storage service --------------------------------------------------------
SERVICE_UUID = "30295780-4301-eabd-2904-2849adfeae43"
CMD_CHAR = "30295781-4301-eabd-2904-2849adfeae43"     # write+notify: command sink
STATUS_CHAR = "30295782-4301-eabd-2904-2849adfeae43"  # read: 16B status block

# -- Time-sync service (RTC; lives on the audio service) --------------------
RTC_WRITE_CHAR = "19b10031-e8f2-537e-4f6c-d104768a1214"  # write u32 epoch to set RTC
RTC_READ_CHAR = "19b10032-e8f2-537e-4f6c-d104768a1214"   # read u32 epoch (device RTC)

# -- Standard BLE Battery Service (0x180F) ----------------------------------
BATTERY_CHAR = "00002a19-0000-1000-8000-00805f9b34fb"    # read: u8 battery level %

# -- Commands (first byte; args big-endian) ---------------------------------
CMD_LIST = 0x10
CMD_READ = 0x11
CMD_DELETE = 0x12
CMD_STOP = 0x03

# EOF marker: a single 0x64 (100) status notify closes a READ stream.
EOF_MARKER = 100

# 1-byte status notifies (index 0 == OK). 0xFF is a legacy list error.
STATUS_OK = 0
STATUS_STORAGE_NOT_READY = 9
STATUS_LIST_ERROR = 0xFF
STATUS_NAMES = {
    0: "OK",
    6: "INVALID_COMMAND",
    7: "FILE_NOT_FOUND",
    8: "INDEX_OUT_OF_RANGE",
    9: "STORAGE_NOT_READY",
    10: "SEQ_OUT_OF_RANGE",
}

# Stored-file framing. A stored file is a sequence of independent 440B blocks;
# each READ notify carries a 4B big-endian file-timestamp header then one block.
STORAGE_BLOCK = 440
NOTIFY_HEADER = 4

MAX_STORAGE_BYTES = 503_316_480  # 480 MiB firmware cap on total on-device storage
RTC_MIN_EPOCH = 1_700_000_000    # firmware drops captures timestamped below this
