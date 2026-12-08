"""RPC service for opt-in USB Mass-Storage recorders (``usb.*``).

Provides:
* ``usb.resolve_volume``: resolve a user-chosen folder on a mounted USB recorder
  to ``{volume_uuid, label, subpath, mount_path}`` (rejecting the Mac startup disk).
* ``usb.status``: report which registered ``settings.usb_recorders`` are mounted now.
* ``usb.eject``: explicit user-triggered eject for a registered USB recorder UUID.
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from .capture.usb_volumes import (
    MountedListFn,
    EjectFn,
    VolumeProbeFn,
    eject_volume,
    list_mounted_volumes,
    probe_volume,
    resolve_volume_info,
    _default_eject,
)


class UsbError(ValueError):
    """Refusal from a ``usb.*`` RPC method."""


def handlers(ctx) -> dict[str, Callable[[Any], dict[str, Any]]]:
    """Service list entry point: strictly ``handlers(ctx)`` per ``services.py`` contract."""
    return build_handlers(ctx)


def build_handlers(
    ctx,
    *,
    volume_probe: VolumeProbeFn = probe_volume,
    list_mounted: Optional[MountedListFn] = None,
    ejector: EjectFn = _default_eject,
) -> dict[str, Callable[[Any], dict[str, Any]]]:
    mounted_fn = list_mounted or (lambda: list_mounted_volumes(volume_probe=volume_probe))

    def resolve(params: Any) -> dict[str, Any]:
        if not isinstance(params, dict) or not isinstance(params.get("path"), str) or not params["path"].strip():
            raise UsbError("path must be a non-empty string")
        try:
            return resolve_volume_info(params["path"], volume_probe=volume_probe)
        except ValueError as exc:
            raise UsbError(str(exc)) from exc

    def status(_params: Any) -> dict[str, Any]:
        settings = ctx.settings()
        recorders = list(getattr(settings, "usb_recorders", ()))
        mounted = {info.volume_uuid: info for info in mounted_fn()}
        items = []
        for rec in recorders:
            vol_uuid = rec["volume_uuid"]
            info = mounted.get(vol_uuid)
            items.append({
                "volume_uuid": vol_uuid,
                "label": rec["label"],
                "subpath": rec.get("subpath", ""),
                "enabled": bool(rec.get("enabled", True)),
                "mounted": info is not None,
                "mount_path": str(info.mount_path) if info is not None else None,
            })
        return {"recorders": items}

    def eject(params: Any) -> dict[str, Any]:
        if not isinstance(params, dict) or not isinstance(params.get("volume_uuid"), str) or not params["volume_uuid"].strip():
            raise UsbError("volume_uuid must be a non-empty string")
        vol_uuid = params["volume_uuid"].strip()
        settings = ctx.settings()
        registered = {r["volume_uuid"]: r for r in getattr(settings, "usb_recorders", ())}
        if vol_uuid not in registered:
            raise UsbError("This USB recorder is not registered in Escuchito")
        mounted = {info.volume_uuid: info for info in mounted_fn()}
        info = mounted.get(vol_uuid)
        if info is None:
            raise UsbError("This USB recorder is already disconnected")
        try:
            result = eject_volume(
                info.mount_path,
                ejector=ejector,
                expected_uuid=vol_uuid,
                volume_probe=volume_probe,
            )
        except (ValueError, RuntimeError) as exc:
            raise UsbError(str(exc)) from exc
        return {**result, "volume_uuid": vol_uuid, "label": registered[vol_uuid]["label"]}

    return {
        "usb.resolve_volume": resolve,
        "usb.status": status,
        "usb.eject": eject,
    }
