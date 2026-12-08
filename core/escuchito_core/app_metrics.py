"""Pure timestamp and telemetry helpers for ``app_service.py``.

Extracted by responsibility so ``app_service.py`` stays under its file-size baseline.
"""
from __future__ import annotations

import importlib.util
import math
import os
import shutil
from datetime import datetime, timedelta, timezone

from .capture.device_sync.protocol import MAX_STORAGE_BYTES
from .models import store as model_store


def build_health_checks(paths, settings, children) -> dict:
    """Build the ``health`` RPC checks payload."""
    checks = []
    usage = shutil.disk_usage(paths.home)
    checks.append({"id": "disk", "status": "ok" if usage.free > 1_000_000_000 else "warning", "detail": f"{usage.free} bytes free"})
    checks.append({"id": "permissions", "status": "ok" if os.access(paths.home, os.W_OK) else "error", "detail": str(paths.home)})
    for module in ("sqlite3", "sounddevice"):
        try:
            available = importlib.util.find_spec(module) is not None
            status, detail = ("ok", "available") if available else ("error", "not installed")
        except Exception as exc:
            status, detail = "error", f"{type(exc).__name__}: {exc}"
        checks.append({"id": f"dependency:{module}", "status": status, "detail": detail})
    try:
        from .pipeline.decode import find_ffmpeg
        checks.append({"id": "audio-decoder", "status": "ok", "detail": find_ffmpeg()})
    except Exception as exc:
        checks.append({"id": "audio-decoder", "status": "error", "detail": str(exc)})
    checks.append(model_store.health_check(paths, settings))
    for role, proc in list(children.items()):
        checks.append({"id": role, "status": "ok" if proc.poll() is None else "error", "detail": "running" if proc.poll() is None else f"exited ({proc.returncode}); see {paths.home / 'logs' / (role + '.log')}"})
    checks.append({"id": "consent", "status": "ok" if settings.consent_accepted else "warning", "detail": "consent accepted" if settings.consent_accepted else "onboarding consent required"})
    return {"checks": checks}


def _metric_number(value, *, upper=None, integer=False):
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0 or (upper is not None and number > upper):
        return None
    if integer and number != int(number):
        return None
    return int(number) if integer else number


def _parse_timestamp(value):
    if value is None:
        return None
    try:
        text = str(value).strip()
        if isinstance(value, (int, float)) or text.replace(".", "", 1).isdigit():
            return datetime.fromtimestamp(float(value), timezone.utc)
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _iso_timestamp(value):
    return value.isoformat() if value is not None else None


def _stale_metric(value, updated_at, connected, claimed_at):
    if value is None or updated_at is None or not connected:
        return True
    now = datetime.now(timezone.utc)
    return (
        updated_at < now - timedelta(seconds=60)
        or updated_at > now
        or (claimed_at is not None and updated_at < claimed_at)
    )


def _storage_percent(raw):
    value = _metric_number(raw)
    return None if value is None else min(100.0, max(0.0, value / MAX_STORAGE_BYTES * 100.0))
