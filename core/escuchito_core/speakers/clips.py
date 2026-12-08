"""SPK-5: a five-second clip of each speaker, kept after the recording's audio expires.

The clip is ``CLIP_S`` from the middle of the speaker's longest solo stretch (the part of
a turn where nobody else speaks; its longest turn when it never speaks alone), kept
inside the segment that holds that middle, as #17's naming-clip measure took it
(``spk_score.naming_clips``). It is encoded in the kept format (AUD-2: HE-AAC mono
32 kbps ``.m4a``) and named ``<session id>-<label>.m4a`` in ``<home>/clips/``.

Every clip is written through the one durability primitive (lesson L11):
``pipeline.publish.atomic_publish`` installs the encoded file from the step's temporary
folder, which lies in the same home, and syncs the folder before the store records it.

``own_folder`` is the one check of the step's own folders (AUD-7: audio and clips stay
under the app's home): ``<home>/clips`` here, and the job's ``<home>/speakers-tmp/<id>``.
Every place the step writes or removes goes through it first, and a removal then works
through the folder it opened without following a link. An install also checks the two
entries ``atomic_publish`` may write in that folder (``_own_entry``).
"""
from __future__ import annotations

import os
import re
import stat
import wave
from pathlib import Path

import numpy as np

from .. import fs_durability
from ..pipeline.publish import atomic_publish
from . import constants, embed
from .diarize import RATE, SessionAudio, afconvert

# The kept format (AUD-2), the same converter and arguments as kept audio.
ENCODE_ARGS = ("-f", "m4af", "-d", "aach", "-b", "32000")
ENCODE_TIMEOUT_S = 120
_NAME = re.compile(r"^(\d+)-(\d+)\.m4a$")


class NotOwnFolder(OSError):
    """A folder of the step, or an entry a clip's install writes, is a link or not of its
    own kind: nothing goes through it (AUD-7)."""


def own_folder(home: Path, folder: Path, *, make: bool = True, new: bool = False) -> Path:
    """``folder``, checked as one of the speaker step's own folders under ``home``.

    Every part of ``folder`` below ``home`` must be a real folder, never a link or a file
    (the home itself may be reached through a link: that is where the user put it). A
    missing part is made, or with ``make=False`` raises ``FileNotFoundError``; with
    ``new`` the last part must not exist at all (anything there, a link included, is
    refused) and is made new. Raises ``NotOwnFolder`` otherwise."""
    try:
        parts = Path(folder).relative_to(home).parts
    except ValueError:
        parts = ()
    if not parts or ".." in parts:
        raise NotOwnFolder(f"{folder} is not a folder of its own under the app's home")
    at = Path(home)
    for i, name in enumerate(parts):
        at = at / name
        if new and i == len(parts) - 1:
            _make(at)   # exclusive: FileExistsError for anything already there
            continue
        try:
            mode = os.lstat(at).st_mode
        except FileNotFoundError:
            if not make:
                raise
            _make(at)
            continue
        if not stat.S_ISDIR(mode):
            raise NotOwnFolder(f"{at} is a link or not a folder; the speaker step neither "
                               f"writes nor removes through it")
    return at


def _make(folder: Path) -> None:
    os.mkdir(folder)
    fs_durability.fsync_directory(folder.parent, on_unsupported=fs_durability.Unsupported.SKIP)


def clip_name(session_id: int, label: int) -> str:
    return f"{int(session_id)}-{int(label)}.m4a"


def window(audio: SessionAudio, turns: list, speaker) -> tuple:
    """``(start_s, seconds)`` of ``speaker``'s clip in the decoded audio. ``turns`` are
    every speaker's ``(start_s, end_s, speaker)`` there, so solo speech can be found;
    stretches are cut where segments meet, as turns are on the session clock, and where a
    segment's audio leaves that clock (``SessionAudio.split``), so the window lies on it."""
    def heard(spans):
        return [part for a, b in spans for part in audio.split(a, b)]
    parts = (heard(embed.solo_spans(turns).get(speaker, []))
             or heard((s, e) for s, e, k in turns if k == speaker))
    if not parts:
        raise ValueError(f"speaker {speaker} has no turn on the session clock")
    s, e = max(parts, key=lambda x: x[1] - x[0])
    mid = (s + e) / 2
    lo, hi = audio.segment_span(mid)
    start = max(lo, mid - constants.CLIP_S / 2)
    end = min(hi, start + constants.CLIP_S)
    start = max(lo, end - constants.CLIP_S)
    return start, end - start


def write(audio: SessionAudio, start_s: float, seconds: float, paths, name: str, work: Path) -> Path:
    """Encode the clip in ``work`` and install it as ``<home>/clips/<name>`` (replacing a
    stale one); returns its path."""
    pcm = audio.read(start_s, seconds)
    wav, encoded = work / f"{Path(name).stem}.wav", work / name
    with wave.open(str(wav), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes((np.clip(pcm, -1.0, 1.0) * 32767).astype("<i2").tobytes())
    afconvert([*ENCODE_ARGS, str(wav), str(encoded)], ENCODE_TIMEOUT_S)
    wav.unlink()
    folder = own_folder(paths.home, paths.clips_dir)
    final = folder / name
    for entry in (final, folder / f".tmp-{name}"):   # atomic_publish's fallback copy (publish.py:170)
        _own_entry(entry)
    atomic_publish(encoded, final, overwrite=True)
    return final


def _own_entry(entry: Path) -> None:
    """``entry`` is absent or a regular file with one link, or the clip is refused
    (``NotOwnFolder``): ``atomic_publish`` replaces ``<name>`` and, when that fails,
    copies into ``.tmp-<name>``, a copy that would follow a link out of the home, or
    write into a file another name shares (AUD-7)."""
    try:
        st = os.lstat(entry)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise NotOwnFolder(f"{entry} is a link or not a file of its own; no clip is installed "
                           f"through it")


def remove_unrecorded(paths, session_id: int) -> int:
    """Remove the clips of ``session_id`` in ``<home>/clips`` that no row records: written
    by a run of its job that stopped before the store recorded them. Only call it while
    the recording has no speaker rows. Only regular files named ``<session id>-<label>.m4a``
    go; anything else is left. Returns how many went."""
    try:
        folder = own_folder(paths.home, paths.clips_dir, make=False)
    except FileNotFoundError:
        return 0
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        gone = 0
        for name in os.listdir(fd):
            m = _NAME.match(name)
            if m is None or int(m.group(1)) != int(session_id):
                continue
            if stat.S_ISREG(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
                os.unlink(name, dir_fd=fd)
                gone += 1
        return gone
    finally:
        os.close(fd)
