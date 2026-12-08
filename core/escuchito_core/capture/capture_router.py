"""One ``CaptureController`` in front of the mic and device controllers.

Extracted from ``capture/device_controller.py`` by responsibility so routing
between ``mic`` and ``omi`` lives in its own focused module while
``device_controller.py`` re-exports ``CaptureRouter`` for backward compatibility.
"""
from __future__ import annotations

from typing import Optional

from ._log import get

log = get("capture.device_controller")

SOURCE = "omi"
MIC = "mic"


class CaptureRouter:
    """One ``CaptureController`` in front of the mic and device controllers.

    The supervisor keeps dispatching to a single object, so invariant I8 (capture is
    reachable only by consuming a command row) is untouched by having two sources.
    """

    def __init__(self, mic, device=None, *, device_supports_live: bool = True) -> None:
        self.mic = mic
        self.device = device
        self._device_supports_live = bool(device_supports_live)

    def _for_payload(self, payload: Optional[dict], command: str):
        chosen, why = self._route((payload or {}).get("source"))
        log.info("%s -> %s: %s", command, MIC if chosen is self.mic else SOURCE, why)
        return chosen

    def _route(self, source):
        if source == MIC:
            return self.mic, "the payload named the mic"
        if source == SOURCE:
            if not self._device_supports_live:
                raise RuntimeError(
                    "the claimed wearable does not support live audio capture (flash-drain only); "
                    "record with the Mac microphone instead"
                )
            return self._require_device(source), "the payload named the device"
        if source is not None:
            raise ValueError(
                f"command named unknown capture source {source!r}; expected {MIC!r} or "
                f"{SOURCE!r} (an unrecognised source is refused rather than defaulted, "
                f"because defaulting it to the device is the 2026-07-29 failure)"
            )
        if self.device is not None and self._device_supports_live:
            return self.device, (
                "the payload named NO source, and the device is the default whenever it "
                "is available"
            )
        if self.device is not None and not self._device_supports_live:
            return self.mic, (
                "the claimed wearable is flash-drain only (live_audio=False), so live capture "
                "routes to the mic"
            )
        return self.mic, (
            "the payload named no source and this daemon has no device path (no BLE, "
            "or the adapter failed to build), so the mic still records"
        )

    def _require_device(self, source: str):
        if self.device is None:
            raise RuntimeError(
                f"command targeted source {source!r} but the device capture path is not "
                f"available in this daemon (no BLE runtime was built)"
            )
        return self.device

    def _live(self):
        if self.device is not None and self.device.is_capturing:
            return self.device
        if self.mic.is_capturing:
            return self.mic
        return None

    def start_capture(self, payload: Optional[dict] = None) -> None:
        self._for_payload(payload, "start_capture").start_capture(payload)

    def stop_capture(self, payload: Optional[dict] = None) -> None:
        live = self._live()
        if live is None:
            return
        live.stop_capture(payload)

    def end_session(self, payload: Optional[dict] = None) -> None:
        live = self._live()
        (live if live is not None else self.mic).end_session(payload)

    def switch_source(self, payload: Optional[dict] = None) -> None:
        self._for_payload(payload, "switch_source").switch_source(payload)

    def accept_failover(self, payload: Optional[dict] = None) -> None:
        self.mic.accept_failover(payload)

    def decline_failover(self, payload: Optional[dict] = None) -> None:
        self.mic.decline_failover(payload)

    def sync_now(self, payload: Optional[dict] = None):
        return self._require_device("sync_now").sync_now(payload)

    def sync_cancel(self, payload: Optional[dict] = None) -> None:
        self._require_device("sync_cancel").sync_cancel(payload)

    def empty_pendant(self, payload: Optional[dict] = None):
        return self._require_device("empty_pendant").empty_pendant(payload)

    def empty_pendant_cancel(self, payload: Optional[dict] = None) -> None:
        self._require_device("empty_pendant_cancel").empty_pendant_cancel(payload)

    def add_marker(self, payload: Optional[dict] = None) -> None:
        live = self._live()
        if live is None:
            raise RuntimeError("cannot add a marker without a live recording")
        live.add_marker(payload)

    def pump_heartbeat(self) -> None:
        self.mic.pump_heartbeat()
        if self.device is not None:
            self.device.pump_heartbeat()

    def rotate_capture(self) -> Optional[int]:
        rotated = self.mic.rotate_capture()
        if rotated is not None:
            return rotated
        if self.device is not None:
            return self.device.rotate_capture()
        return None

    def poll_device_events(self) -> list:
        if self.device is None:
            return []
        return self.device.poll_device_events()
