"""Idle supervisor memory soak (1.3.1): thousands of real ticks while Bluetooth is heard.

WHAT IS REAL. The supervisor's own startup (``role_startup``), session, failover and
storage-guard engines, ``run_loop`` and its ticks, the mic and device controllers behind
``CaptureRouter``, the device runtime thread with its standby manager and sync
orchestrator, ``BleakOmiLink`` and its claimed-address matcher, and bleak's CoreBluetooth
backend code that turns each advertisement into a device and advertisement record.

WHAT IS STAND-IN. The radio. ``SyntheticAdvertiser`` is the link's ``scanner`` seam: each
scan builds bleak's real CoreBluetooth scanner, feeds it advertisements from peripherals
that are not the claimed device (as the OS delivers them, one loop callback each), and
reports nothing found, which is the out-of-range idle that leaked. The peripherals rotate
like the random addresses of phones nearby. A test Mac reached over ssh is refused
Bluetooth by macOS privacy settings, so a real scan cannot run there.

MODES. ``fixed`` is the shipped wiring (``cli.main`` installs the NSData fix for the
supervisor; the runtime builds its loop with ``objc_memory.new_event_loop``). ``broken`` is
the 1.3.0 shape: a plain asyncio loop and no NSData fix.

Prints one JSON object (and writes it to ``--json``). By hand:
    cd core && PYTHONPATH=. python -m tests.soak_supervisor_memory --mode fixed --ticks 50000
"""
from __future__ import annotations

import argparse
import asyncio
import functools
import gc
import json
import logging
import sys
import tempfile
import threading
import time
import tracemalloc
from pathlib import Path
from typing import Any, Optional

from tests._objc_churn import native_heap, phys_footprint

# Synthetic and valid: never a real device's identifier.
CLAIMED_ADDRESS = "00000000-0000-4000-8000-0000000000A1"


class SyntheticAdvertiser:
    """The ``scanner`` seam of ``BleakOmiLink``: drive bleak's real CoreBluetooth scanner
    code with synthetic advertisements, then report the claimed device not found."""

    def __init__(self, ads_per_scan: int, devices: int = 40, rotate_every: int = 10) -> None:
        self.ads_per_scan = ads_per_scan
        self.devices = devices
        self.rotate_every = rotate_every
        self.scans = 0
        self.ads = 0
        self._peripherals: list = []

    def _rotate(self) -> None:
        from Foundation import NSObject, NSUUID
        import objc

        cls = _peripheral_class(NSObject, NSUUID, objc)
        self._peripherals = [cls.alloc().initWithName_(f"Device {i}") for i in range(self.devices)]

    async def __call__(self, matcher, timeout: float) -> Optional[Any]:
        from bleak.backends.corebluetooth.scanner import BleakScannerCoreBluetooth
        from CoreBluetooth import CBUUID
        from Foundation import NSArray, NSData, NSDictionary, NSNumber

        if self.scans % self.rotate_every == 0:
            self._rotate()
        self.scans += 1
        scanner = BleakScannerCoreBluetooth(None, None, "active", cb={})
        manager = scanner._manager

        async def no_radio(*_args, **_kwargs):
            return None

        manager.wait_until_ready = no_radio
        manager.start_scan = no_radio
        manager.stop_scan = no_radio
        found: list = []
        scanner.register_detection_callback(
            lambda device, adv: found.append(device) if matcher(device, adv) else None
        )
        await scanner.start()
        loop = asyncio.get_running_loop()
        try:
            for i in range(self.ads_per_scan):
                peripheral = self._peripherals[i % len(self._peripherals)]
                adv = NSDictionary.dictionaryWithDictionary_({
                    "kCBAdvDataLocalName": "Phone",
                    "kCBAdvDataIsConnectable": NSNumber.numberWithBool_(True),
                    "kCBAdvDataManufacturerData": NSData.dataWithBytes_length_(
                        b"\x4c\x00\x10\x05\x01\x18\x2a\x9b\x77", 9),
                    "kCBAdvDataServiceUUIDs": NSArray.arrayWithArray_(
                        [CBUUID.UUIDWithString_("FE9F")]),
                    "kCBAdvDataServiceData": NSDictionary.dictionaryWithDictionary_(
                        {CBUUID.UUIDWithString_("FE9F"): NSData.dataWithBytes_length_(b"\x01\x02", 2)}),
                    "kCBAdvDataTxPowerLevel": NSNumber.numberWithInt_(12),
                })
                # How CoreBluetooth's queue reaches bleak: one loop callback per report.
                loop.call_soon(manager.did_discover_peripheral, manager.central_manager,
                               peripheral, adv, NSNumber.numberWithInt_(-60 - i % 30))
                self.ads += 1
                if i % 25 == 24:
                    await asyncio.sleep(0)
            await asyncio.sleep(0)
        finally:
            await scanner.stop()
        return found[0] if found else None


@functools.lru_cache(maxsize=1)
def _peripheral_class(NSObject, NSUUID, objc):
    class SoakPeripheral(NSObject):
        """Answers the two calls bleak makes on a CBPeripheral during discovery."""

        def initWithName_(self, name):
            self = objc.super(SoakPeripheral, self).init()
            if self is None:
                return None
            self._identifier = NSUUID.UUID()
            self._name = name
            return self

        def identifier(self):
            return self._identifier

        def name(self):
            return self._name

    return SoakPeripheral


class _Sampling:
    """Wraps the real controller; counts ticks through ``pump_heartbeat`` (run_loop calls
    it once per tick, on the main thread) and samples memory at fixed tick counts."""

    def __init__(self, inner, advertiser, stop, ticks, samples, warmup) -> None:
        self._inner = inner
        self._advertiser = advertiser
        self._stop = stop
        self._ticks_wanted = ticks
        step = max(1, (ticks - warmup) // samples)
        self._at = {warmup + k * step for k in range(samples + 1)} | {ticks}
        self.ticks = 0
        self.samples: list = []

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def pump_heartbeat(self) -> None:
        self._inner.pump_heartbeat()
        self.ticks += 1
        if self.ticks in self._at:
            gc.collect()
            blocks, size = native_heap()
            self.samples.append({
                "tick": self.ticks,
                "ads": self._advertiser.ads,
                "scans": self._advertiser.scans,
                "native_blocks": blocks,
                "native_bytes": size,
                "python_bytes": tracemalloc.get_traced_memory()[0],
                "footprint_bytes": phys_footprint(),
                "t": time.monotonic(),
            })
        if self.ticks >= self._ticks_wanted:
            self._stop.set()


def _slope(samples, x: str, y: str) -> float:
    xs = [s[x] for s in samples]
    ys = [s[y] for s in samples]
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    var = sum((a - mx) ** 2 for a in xs)
    return 0.0 if var == 0 else sum((a - mx) * (b - my) for a, b in zip(xs, ys)) / var


def run(mode: str, ticks: int, ads_per_scan: int, interval_s: float, warmup: int,
        samples: int, scan_gap_s: float = 0.05) -> dict:
    from unittest import mock

    from escuchito_core import cli, objc_memory, runtime, supervisor
    from escuchito_core.capture.adapter import claimed_supports_live, get_adapter, read_claimed_adapter
    from escuchito_core.capture.claim import Candidate, persist_claim
    from escuchito_core.capture.controller import MicCaptureController
    from escuchito_core.capture.device_address import claimed_address
    from escuchito_core.capture.device_controller import CaptureRouter, DeviceCaptureController
    from escuchito_core.capture.device_runtime import DeviceRuntime
    from escuchito_core.capture.omi_link import BleakOmiLink
    from escuchito_core.capture.standby import StandbyManager
    from escuchito_core.config import Paths
    from escuchito_core.pipeline.failover import FailoverEngine
    from escuchito_core.pipeline.sessions import SessionEngine
    from escuchito_core.startup import role_startup

    patches = []
    if mode == "fixed":
        # Exactly what cli.main does for this role before dispatching it.
        assert runtime.SUPERVISOR in cli.BLE_ROLES
        objc_memory.install_nsdata_buffer_fix()
    else:
        patches.append(mock.patch.object(objc_memory, "new_event_loop", asyncio.new_event_loop))
    for patch in patches:
        patch.start()

    tracemalloc.start(1)
    stop = threading.Event()
    advertiser = SyntheticAdvertiser(ads_per_scan)
    with tempfile.TemporaryDirectory(prefix="escuchito-soak-") as tmp:
        home = Path(tmp)
        paths = Paths(home=home, transcripts_dir=home / "transcripts")
        with role_startup(runtime.SUPERVISOR, paths) as state:
            persist_claim(state.conn, Candidate(address=CLAIMED_ADDRESS, name="Omi", rssi=-60))
            address = claimed_address(state.conn)
            sessions = SessionEngine(state.conn)
            failover = FailoverEngine(state.conn, session_engine=sessions)
            mic = MicCaptureController(state.conn, paths, sessions, failover=failover)
            adapter = get_adapter(read_claimed_adapter(state.conn))
            device_runtime = None

            def link_factory():
                return BleakOmiLink(paths.staging_dir, address=address, scanner=advertiser,
                                    scan_timeout=1.0)

            # As build_device_side builds it, with standby's out-of-range retry shortened
            # from up to 60 s to ``scan_gap_s``, so the soak hears tens of thousands of
            # advertisements (hundreds of thousands on a long run), not dozens. It measures
            # per-advertisement cost; per-scan cost has fewer scans to show in. Not
            # shorter: bleak builds a CoreBluetooth manager per scan, and CoreBluetooth
            # tears each one down asynchronously; scans back to back outran that teardown
            # and its backlog grew by about 1.6 KB a scan, which a 50 ms gap (still about
            # 1,000 times production's rate) removes.
            device_runtime = DeviceRuntime(
                paths,
                link_factory=link_factory,
                orchestrator_factory=lambda rt_conn: adapter.create_orchestrator(
                    rt_conn, paths, device_runtime),
                standby_factory=functools.partial(
                    StandbyManager, reconnect_initial_s=scan_gap_s, reconnect_max_s=scan_gap_s),
            )
            device_runtime.start()
            device = DeviceCaptureController(state.conn, paths, sessions, device_runtime, failover)
            controller = _Sampling(
                CaptureRouter(mic, device, device_supports_live=claimed_supports_live(state.conn)),
                advertiser, stop, ticks, samples, warmup,
            )
            started = time.monotonic()
            try:
                ran = supervisor.run_loop(state, controller, stop=stop, sessions=sessions,
                                          failover=failover, interval_s=interval_s)
            finally:
                device_runtime.stop()
            elapsed = time.monotonic() - started
    tracemalloc.stop()
    for patch in patches:
        patch.stop()

    measured = [s for s in controller.samples if s["tick"] >= warmup]
    first, last = measured[0], measured[-1]
    ads = last["ads"] - first["ads"]
    return {
        "mode": mode,
        "ticks": ran,
        "elapsed_s": round(elapsed, 1),
        "scans": advertiser.scans,
        "ads": advertiser.ads,
        "scan_gap_s": scan_gap_s,
        "warmup_ticks": warmup,
        "measured_ticks": last["tick"] - first["tick"],
        "measured_ads": ads,
        "native_bytes_growth": last["native_bytes"] - first["native_bytes"],
        "native_blocks_growth": last["native_blocks"] - first["native_blocks"],
        "python_bytes_growth": last["python_bytes"] - first["python_bytes"],
        "footprint_bytes_growth": last["footprint_bytes"] - first["footprint_bytes"],
        "native_bytes_per_ad": round(_slope(measured, "ads", "native_bytes"), 2),
        "python_bytes_per_ad": round(_slope(measured, "ads", "python_bytes"), 2),
        "native_bytes_per_tick": round(_slope(measured, "tick", "native_bytes"), 2),
        "python_bytes_per_tick": round(_slope(measured, "tick", "python_bytes"), 2),
        "samples": controller.samples,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--mode", choices=("fixed", "broken"), required=True)
    parser.add_argument("--ticks", type=int, default=4000)
    parser.add_argument("--ads-per-scan", type=int, default=150)
    parser.add_argument("--scan-gap", type=float, default=0.05,
                        help="seconds between scans (production: up to 60)")
    parser.add_argument("--tick-interval", type=float, default=0.002)
    parser.add_argument("--warmup", type=int, default=None,
                        help="ticks before the first measured sample (default: a quarter)")
    parser.add_argument("--samples", type=int, default=12)
    parser.add_argument("--json", type=Path, default=None)
    args = parser.parse_args(argv)
    # Every scan ends in standby's "no advertisement received" warning; thousands of them
    # on stderr would bury a real failure.
    logging.basicConfig(level=logging.ERROR)
    warmup = args.warmup if args.warmup is not None else max(1, args.ticks // 4)
    result = run(args.mode, args.ticks, args.ads_per_scan, args.tick_interval, warmup,
                 args.samples, args.scan_gap)
    text = json.dumps(result, indent=1)
    if args.json is not None:
        args.json.write_text(text)
    summary = {k: v for k, v in result.items() if k != "samples"}
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    sys.exit(main())
