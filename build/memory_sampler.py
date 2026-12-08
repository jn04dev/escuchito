"""The sampler of ``build/smoke_memory.py``: which processes NFR-2 counts, and one reading of them (PKG-4, SAT-2).

Each sample lists the processes with ``ps`` and reads them with one ``/usr/bin/footprint``
call. Counted: the top process (the shell, or the core's ``app`` role run alone) and every
descendant of it (the core's app, worker and supervisor roles, the resource tracker, and
the summary helper and the converter while they run), and, with the shell, its WebKit
helper processes: a WebKit helper is a launchd child, so it is matched by name, by the
process that macOS holds responsible for it, and by being new since the launch. A process
once found from the top is read until it exits, by its pid and start time, even after its
parent exits and it is re-parented to PID 1 (a converter whose worker was replaced, for
one), and so is anything it starts. A tracked process with no reading is told apart as
exited (``ps`` no longer lists it, or a zombie) or live (a gap). The verdict on the samples
is ``build/memory_verdict.py``'s.
"""
from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from memory_verdict import CORE_ROLES, MIB  # noqa: E402 - build/memory_verdict.py

# Time limits on the measurement commands, so a reading that hangs is a gap and the
# sampler still stops; the run waits for it longer than one reading can take.
FOOTPRINT_S, PS_S = 30, 10
JOIN_S = FOOTPRINT_S + 2 * PS_S + 10


def _responsible():
    try:
        fn = ctypes.CDLL(None).responsibility_get_pid_responsible_for_pid
    except AttributeError:
        return lambda pid: None
    fn.restype, fn.argtypes = ctypes.c_int, [ctypes.c_int]
    return lambda pid: fn(pid)


RESPONSIBLE = _responsible()


def process_table() -> dict[int, tuple[int, str, str]]:
    """``{pid: (ppid, start, command)}``. The start time (``lstart``, read in the C locale,
    where it is always five words) tells a process from a later one given the same pid."""
    out = subprocess.run(["ps", "-axo", "pid=,ppid=,lstart=,command="], check=True, capture_output=True, text=True,
                         timeout=PS_S, env={**os.environ, "LC_ALL": "C"}).stdout
    table = {}
    for line in out.splitlines():
        fields = line.split(None, 7)
        if len(fields) == 8:
            table[int(fields[0])] = (int(fields[1]), " ".join(fields[2:7]), fields[7])
    return table


def role_of(command: str) -> str:
    words = command.split()
    if "resource_tracker" in command:
        return "resource tracker"
    if "escuchito-summarize" in command:
        return "summary helper"
    if os.path.basename(words[0]) == "afconvert":
        return "converter"
    if os.path.basename(words[0]) == "ffmpeg":
        return "ffmpeg"
    for role in CORE_ROLES:
        if words[-1] == role or words[-2:] == [role, "--client"]:
            return role
    return "other"


def tracked(top: int, before: set[int], app_mode: bool, known: dict[int, str]) -> list[dict]:
    """Every process NFR-2 names, found from the top process (see the module docstring).
    ``known`` holds each process found from the top by an earlier call, pid to start time:
    one still running with that start time is found again, with what it has started, after
    its parent exits and it is re-parented to PID 1; a pid now another process's is not.
    This call's finds replace ``known``."""
    table = process_table()
    kept = [pid for pid, start in known.items() if pid in table and table[pid][1] == start]
    roles, queue = {}, [*reversed(kept), top]  # the top's tree first, then the kept ones
    while queue:
        pid = queue.pop()
        if pid in roles or pid not in table:
            continue
        roles[pid] = ("shell" if app_mode else "app") if pid == top else role_of(table[pid][2])
        queue.extend(child for child, (parent, _start, _command) in table.items() if parent == pid)
    known.clear()
    known.update((pid, table[pid][1]) for pid in roles)
    found = [{"pid": pid, "role": role} for pid, role in roles.items()]
    if app_mode:
        owners = {top, RESPONSIBLE(top)}
        for pid, (_parent, _start, command) in table.items():
            if "com.apple.WebKit" in command and pid not in before and RESPONSIBLE(pid) in owners:
                found.append({"pid": pid, "role": "webkit " + command.rsplit(".", 1)[-1].split()[0]})
    return found


def footprint(processes: list[dict], scratch: Path) -> tuple[dict, str | None]:
    """``({pid: bytes}, gap)`` from one ``footprint`` call. The last report is removed first,
    so it is never read again; a non-zero exit, or a report missing or unreadable, is a gap
    (``gap`` says why) with no reading. A pid that exited in between is only left out: one
    gone before the call is not in the report, and one that exits while it is read has an
    entry with ``errors`` and no ``footprint`` value. ``exited`` then judges each pid left out."""
    report = scratch / "footprint.json"
    report.unlink(missing_ok=True)
    try:
        done = subprocess.run(["/usr/bin/footprint", "-f", "bytes", "--noCategories", "-j", str(report),
                               *[str(p["pid"]) for p in processes]], capture_output=True, text=True, timeout=FOOTPRINT_S)
    except subprocess.TimeoutExpired:
        return {}, f"footprint did not answer within {FOOTPRINT_S} s"
    if done.returncode != 0:
        return {}, f"footprint exited {done.returncode}: {done.stderr.strip()[-300:]}"
    try:
        entries = json.loads(report.read_text())["processes"]
        return {int(p["pid"]): int(p["footprint"]) for p in entries if "footprint" in p}, None
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return {}, f"footprint's report cannot be read ({exc})"


def exited(pids: list[int]) -> set[int]:
    """Of ``pids``, those confirmed gone: not listed by ``ps``, or a zombie. If ``ps`` itself
    fails, none is confirmed (exit 1 with no error is ``ps``'s "no such process")."""
    done = subprocess.run(["ps", "-o", "pid=,stat=", "-p", ",".join(map(str, pids))], capture_output=True, text=True,
                          timeout=PS_S)
    if done.returncode not in (0, 1) or done.stderr.strip():
        return set()
    alive = {int(f[0]) for f in map(str.split, done.stdout.splitlines()) if len(f) == 2 and not f[1].startswith("Z")}
    return set(pids) - alive


class Sampler(threading.Thread):
    """Samples until ``stop``. Each sample records when its reading began (``start_t``) and
    ended (``t``), the processes measured, each tracked one with no reading (``exited``, or
    ``live``: a gap) and any ``gap`` of the whole reading.
    ``entered`` holds when each phase began, in the samples' seconds; ``error``, why the
    sampler ended early, if it did (the verdict then fails); ``known``, each process found
    from the top so far, pid to start time (``tracked``)."""

    def __init__(self, top: int, before: set[int], app_mode: bool, out: Path, interval: float):
        super().__init__(daemon=True)
        self.top, self.before, self.app_mode, self.out, self.interval = top, before, app_mode, out, interval
        self.stop, self.start_s = threading.Event(), time.monotonic()
        self._phase, self.entered, self.samples = "idle-before", {"idle-before": 0.0}, []
        self.error: str | None = None
        self.known: dict[int, str] = {}

    @property
    def phase(self) -> str:
        return self._phase

    @phase.setter
    def phase(self, value: str) -> None:
        if value != self._phase:
            self.entered[value] = time.monotonic() - self.start_s
        self._phase = value

    def take(self) -> dict:
        began = time.monotonic() - self.start_s  # ``start_t``: what the after deadline is held to
        try:
            procs = tracked(self.top, self.before, self.app_mode, self.known)
            sizes, gap = footprint(procs, self.out) if procs else ({}, None)
            unread = [p for p in procs if p["pid"] not in sizes]
            gone = exited([p["pid"] for p in unread]) if unread else set()
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            procs, sizes, unread, gone, gap = [], {}, [], set(), f"the processes could not be listed ({exc})"
        rows = [{**p, "bytes": sizes[p["pid"]]} for p in procs if p["pid"] in sizes]
        return {"t": round(time.monotonic() - self.start_s, 1), "start_t": round(began, 1), "phase": self.phase,
                "total_mib": round(sum(r["bytes"] for r in rows) / MIB, 1), "processes": rows,
                "unmeasured": [{**p, "state": "exited" if p["pid"] in gone else "live"} for p in unread], "gap": gap}

    def run(self) -> None:
        """Samples every ``interval`` until ``stop``, then once more: that last reading
        begins once the stop is made, after the after period has passed, so the evidence
        reaches its end. A stop made while a reading runs is followed by one more."""
        tick = time.monotonic()
        try:
            with (self.out / "samples.jsonl").open("a") as log:
                while True:
                    stopped = self.stop.is_set()  # before the reading, so the last one begins after the stop
                    sample = self.take()
                    self.samples.append(sample)
                    log.write(json.dumps(sample) + "\n")
                    log.flush()
                    if stopped:
                        return
                    tick += self.interval
                    self.stop.wait(max(0.0, tick - time.monotonic()))
        except Exception as exc:  # noqa: BLE001 - any failure ends the evidence; the verdict names it
            self.error = f"the sampler failed at t={time.monotonic() - self.start_s:.1f} s: {type(exc).__name__}: {exc}"
