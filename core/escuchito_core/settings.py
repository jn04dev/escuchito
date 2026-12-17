"""Persisted app settings.

Settings live beside the local SQLite store, never in the synced transcript
folder.  Writes use a same-directory temporary file followed by ``os.replace``
so a power loss cannot leave a half-written JSON document.  The app service
passes ``ESCUCHITO_SETTINGS_FILE`` to its child roles; this is the seam for
runtime settings without adding columns to the frozen core schema.
"""
from __future__ import annotations

import json
import math
import os
import re
import tempfile
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path
from typing import Any, Mapping, Optional

from .models.store import SPEECH_MODEL_ID
from .speakers.constants import CLUSTER_THRESHOLD, CLUSTER_THRESHOLD_MAX, CLUSTER_THRESHOLD_MIN

SETTINGS_FILENAME = "settings.json"
ENV_SETTINGS_FILE = "ESCUCHITO_SETTINGS_FILE"

# Keys of 0.2.10 that 1.0.0 removed (REM-1, MIG-3). Loading a file drops them; setting
# one is refused like any unknown key. The JEV key in the Keychain is left alone.
REMOVED_KEYS = frozenset({"taxonomy", "jev_enabled", "jev_key_source", "jev_key_account",
                          "naming_prompt", "retain_audio"})
# AUD-1: days kept audio lives; None is "forever".
AUDIO_RETENTION_CHOICES = (30, 90, 365, None)
_HHMM = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", re.ASCII)


@dataclass(frozen=True)
class Settings:
    language: str = "en"
    appearance: str = "system"
    onboarding_step: int = 0
    onboarding_complete: bool = False
    consent_accepted: bool = False
    source: str = "mic"
    transcripts_dir: str = ""  # the export folder (MIG-3): label changed, key and precedence kept
    deleted_retention_days: int = 30
    model: str = SPEECH_MODEL_ID  # a catalogue id (MIG-3)
    standby_enabled: bool = True
    watch_folders: tuple[str, ...] = ()
    usb_recorders: tuple[dict[str, Any], ...] = ()
    audio_retention_days: Optional[int] = 30
    day_parts: tuple[str, ...] = ("04:00", "12:00", "17:00", "22:00")  # LIB-5
    suggest_names: bool = False  # SPK-9
    disk_free_floor_gb: float = 5  # AUD-8
    notice_1_0_0_shown: bool = False  # the one-time notice (C9)
    speaker_threshold: float = CLUSTER_THRESHOLD  # SPK-14's clustering threshold (SPK-T)
    auto_approve_speakers: bool = False  # v1.3: name a voice by itself on a sure match (speakers.auto_match)
    # On by default so an organisation's Macs update with no action; installs only when idle.
    auto_update_when_idle: bool = True

    def __post_init__(self) -> None:
        # Accept the JSON-facing list form at call sites while keeping the
        # in-memory value immutable and stable for equality comparisons.
        object.__setattr__(self, "watch_folders", tuple(self.watch_folders))
        object.__setattr__(self, "usb_recorders", tuple(dict(r) for r in self.usb_recorders))
        object.__setattr__(self, "day_parts", tuple(self.day_parts))

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result["watch_folders"] = list(self.watch_folders)
        result["usb_recorders"] = [dict(r) for r in self.usb_recorders]
        result["day_parts"] = list(self.day_parts)
        return result


def settings_path(home: str | Path) -> Path:
    return Path(home).expanduser() / SETTINGS_FILENAME


def _day_parts(value) -> tuple[str, ...]:
    """Four "HH:MM" starts, Morning first, each later than the one before it on the
    clock face counted from Morning (so Night may start after midnight)."""
    if not isinstance(value, (list, tuple)) or len(value) != 4 or not all(
            isinstance(x, str) and _HHMM.fullmatch(x) for x in value):
        raise ValueError('day_parts must be four "HH:MM" start times')
    minutes = [int(x[:2]) * 60 + int(x[3:]) for x in value]
    offsets = [(m - minutes[0]) % 1440 for m in minutes]
    if any(a >= b for a, b in zip(offsets, offsets[1:])):
        raise ValueError("day_parts must run Morning, Afternoon, Evening, Night in order")
    return tuple(value)


def _speaker_threshold(value) -> float:
    """A number from 0.7 to 1.1 inclusive (SPK-14). Comparing before any conversion also
    refuses NaN, the infinities and integers too large for a float."""
    if type(value) not in (int, float) or not CLUSTER_THRESHOLD_MIN <= value <= CLUSTER_THRESHOLD_MAX:
        raise ValueError(f"speaker_threshold must be a number from {CLUSTER_THRESHOLD_MIN} "
                         f"to {CLUSTER_THRESHOLD_MAX}")
    return float(value)


def _usb_recorders(value) -> tuple[dict[str, Any], ...]:
    """Validate opt-in USB mass-storage recorders keyed by volume UUID."""
    if not isinstance(value, (list, tuple)):
        raise ValueError("usb_recorders must be a list of recorder objects")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    allowed_keys = {"volume_uuid", "label", "subpath", "enabled"}
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("each usb_recorders entry must be an object")
        extra = set(item) - allowed_keys
        if extra:
            raise ValueError(f"unknown usb_recorders field(s): {', '.join(sorted(extra))}")
        vol_uuid = item.get("volume_uuid")
        if not isinstance(vol_uuid, str) or not vol_uuid.strip() or "\x00" in vol_uuid:
            raise ValueError("usb_recorders.volume_uuid must be a non-empty string")
        label = item.get("label")
        if not isinstance(label, str) or not label.strip() or "\x00" in label:
            raise ValueError("usb_recorders.label must be a non-empty string")
        subpath = item.get("subpath", "")
        if not isinstance(subpath, str) or "\x00" in subpath:
            raise ValueError("usb_recorders.subpath must be a string")
        if subpath == "":
            clean_sub = ""
        else:
            if subpath.startswith("/") or subpath.startswith("\\"):
                raise ValueError("usb_recorders.subpath must stay relative inside the volume")
            trimmed = subpath.rstrip("/")
            parts = [p for p in trimmed.split("/") if p]
            if not parts or any(p in (".", "..") or not p.strip() for p in parts):
                raise ValueError("usb_recorders.subpath must stay relative inside the volume")
            clean_sub = "/".join(parts)
        enabled = item.get("enabled", True)
        if type(enabled) is not bool:
            raise ValueError("usb_recorders.enabled must be a boolean")
        norm_uuid = vol_uuid.strip()
        if norm_uuid in seen:
            continue
        seen.add(norm_uuid)
        out.append({
            "volume_uuid": norm_uuid,
            "label": " ".join(label.split()),
            "subpath": clean_sub,
            "enabled": enabled,
        })
    return tuple(out)


def validate(values: Mapping[str, Any]) -> dict[str, Any]:
    """Check settings values; returns them normalised. Refuses an unknown key."""
    allowed = {f.name for f in fields(Settings)}
    unknown = set(values) - allowed
    if unknown:
        raise ValueError(f"unknown setting(s): {', '.join(sorted(unknown))}")
    data = dict(values)
    bool_fields = ("onboarding_complete", "consent_accepted", "standby_enabled", "suggest_names", "notice_1_0_0_shown",
                   "auto_approve_speakers", "auto_update_when_idle")
    for name in bool_fields:
        if name in data and type(data[name]) is not bool:
            raise ValueError(f"{name} must be a boolean")
    days = data.get("deleted_retention_days", 30)
    if type(days) is not int or not 0 <= days <= 3650:
        raise ValueError("Deleted retention must be 0 to 3650 whole days")
    kept = data.get("audio_retention_days", 30)
    if not (kept is None or type(kept) is int) or kept not in AUDIO_RETENTION_CHOICES:
        raise ValueError("audio_retention_days must be 30, 90, 365 or null (forever)")
    floor = data.get("disk_free_floor_gb", 5)
    # The range first: ``isfinite`` raises OverflowError on an integer past a float's range.
    if type(floor) not in (int, float) or not 0 <= floor <= 10000 or not math.isfinite(floor):
        raise ValueError("disk_free_floor_gb must be a number from 0 to 10000")
    if data.get("language", "en") not in ("en", "es"):
        raise ValueError("language must be 'en' or 'es'")
    if data.get("appearance", "system") not in ("system", "light", "dark"):
        raise ValueError("appearance must be system, light or dark")
    if data.get("source", "mic") not in ("mic", "omi"):
        raise ValueError("source must be 'mic' or 'omi'")
    if "transcripts_dir" in data and not isinstance(data["transcripts_dir"], str):
        raise ValueError("transcripts_dir must be a string")
    if data.get("model", SPEECH_MODEL_ID) != SPEECH_MODEL_ID:
        raise ValueError(f"model must be {SPEECH_MODEL_ID!r}")
    if not isinstance(data.get("onboarding_step", 0), int) or data.get("onboarding_step", 0) < 0:
        raise ValueError("onboarding_step must be a non-negative integer")
    if "watch_folders" in data:
        if not isinstance(data["watch_folders"], (list, tuple)) or not all(isinstance(x, str) for x in data["watch_folders"]):
            raise ValueError("watch_folders must be a list of strings")
        data["watch_folders"] = tuple(data["watch_folders"])
    if "usb_recorders" in data:
        data["usb_recorders"] = _usb_recorders(data["usb_recorders"])
    if "day_parts" in data:
        data["day_parts"] = _day_parts(data["day_parts"])
    if "speaker_threshold" in data:
        data["speaker_threshold"] = _speaker_threshold(data["speaker_threshold"])
    return data


def load_settings(home: str | Path, *, defaults: Optional[Settings] = None) -> Settings:
    base = defaults or Settings()
    path = settings_path(home)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return base
    except (OSError, json.JSONDecodeError, RecursionError) as exc:   # RecursionError: nested too deep
        raise ValueError(f"cannot read settings {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError("settings file must contain a JSON object")
    # MIG-3: a 0.2.10 file loads. Its removed keys are dropped, and its ``model`` (an MLX
    # repository or "turbo") becomes the catalogue id of the one speech model.
    raw = {key: value for key, value in raw.items() if key not in REMOVED_KEYS}
    if "model" in raw:
        raw["model"] = SPEECH_MODEL_ID
    return replace(base, **validate(raw))


def save_settings(home: str | Path, settings: Settings) -> Settings:
    from .real_home_guard import refuse_real_home

    path = settings_path(home)
    # PD-5, R22: the folder as well as the file. The temporary file and the replace are
    # made in the folder, so a settings link pointing out of a protected home would let
    # the write in past a check on the file alone (B2 of lane L02's round-1 gates).
    refuse_real_home(path.parent, what="settings folder")
    refuse_real_home(path, what="settings file")
    data = validate(settings.to_dict())
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump({**data, "watch_folders": list(data["watch_folders"]),
                       "usb_recorders": [dict(r) for r in data["usb_recorders"]],
                       "day_parts": list(data["day_parts"])}, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        try:
            dir_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    finally:
        try:
            os.unlink(name)
        except FileNotFoundError:
            pass
    return settings


def settings_env(home: str | Path, settings: Settings) -> dict[str, str]:
    """Environment passed to child roles, including all settings as JSON."""
    return {
        ENV_SETTINGS_FILE: str(settings_path(home)),
        "ESCUCHITO_LANGUAGE": settings.language,
        "ESCUCHITO_MODEL": settings.model,
        "ESCUCHITO_STANDBY_ENABLED": "1" if settings.standby_enabled else "0",
    }
