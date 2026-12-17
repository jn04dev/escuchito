"""argv role switch (plan task 12).

The core is INTENDED to ship as one frozen binary, role-switched by its first argument;
that packaging does not exist yet (RUNBOOK.md: "TODO: PyInstaller onedir of the core"), so
today the only entry is ``__main__.py`` -> ``main``. The Tauri shell will spawn the binary
with the role argument; a single interpreter avoids the V1 wrong-interpreter class of
failure. Task 41 must PRESERVE the single-argv-entry property rather than assume it:
``logsetup`` is installed once in ``main``, so a spec with per-role entry scripts would
silently unwire logging for four of five roles.

FIVE roles, and ``ROLES`` below is the authority: supervisor (capture daemon), worker (ASR
+ coordinator + ingest threads), record (enqueue a mic capture), claim (bind one physical
Omi), cli (one-shot maintenance commands over RPC). Earlier versions of this docstring
listed three and ``__main__.py`` listed four; ``claim`` is the one that must run before any
device capture works at all, so omitting it from a role list is not cosmetic.
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import sqlite3
import sys
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import List, Optional

from . import objc_memory

USAGE = ("usage: escuchito-core "
         "{app|supervisor|worker|record|claim|stranded|quarantine|cli} [args...]")

# The role names main dispatches on. Kept as data so the role is validated BEFORE any
# side effect (logging install, state directory creation) rather than by falling through
# the dispatch chain after them.
ROLES = ("app", "supervisor", "worker", "record", "claim", "stranded", "quarantine", "cli")

# How the cli client reaches the core over RPC. The core is spawned and the client
# speaks JSON-RPC to it over the child's stdin/stdout (fd-guarded on the server
# side). Overridable so an integration harness can point the client at a real
# server before an RPC SERVER exists in any role (plan task 33). The value is split on
# whitespace into an argv. Setting it is also the only way to keep the spawn below from
# starting a real worker-role process: see run_cli.
CORE_RPC_CMD_ENV = "ESCUCHITO_CORE_RPC_CMD"


def run_cli(rest: List[str]) -> int:
    """One-shot RPC metadata/command client; never owns the capture processes.

    Usage: escuchito-core cli <method> [JSON object]
    The client app role reads state and enqueues audited commands; it does not
    start, recover, terminate, or replace the running supervisor and worker.
    """
    import json
    import shlex
    from .rpc import RpcClient, RpcError

    if not rest:
        print("usage: escuchito-core cli <method> [JSON object]", file=sys.stderr)
        return 2
    method = rest[0]
    try:
        params = json.loads(rest[1]) if len(rest) == 2 and rest[1].lstrip().startswith("{") else {"args": rest[1:]}
    except json.JSONDecodeError as exc:
        print(f"invalid JSON parameters: {exc}", file=sys.stderr)
        return 2
    custom = os.environ.get(CORE_RPC_CMD_ENV)
    if custom:
        cmd = shlex.split(custom)
    elif getattr(sys, "frozen", False):
        cmd = [sys.executable, "app", "--client"]
    else:
        cmd = [sys.executable, "-m", "escuchito_core", "app", "--client"]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    client = RpcClient.over_process(proc)
    try:
        result = client.call(method, params)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except RpcError as exc:
        print(f"core error: {exc}", file=sys.stderr)
        return 1
    except (ConnectionError, TimeoutError) as exc:
        print(f"could not reach the core: {exc}", file=sys.stderr)
        return 3
    finally:
        client.close()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def run_record(rest: List[str]) -> int:
    """The ``record`` command: enqueue a mic capture, then stop it.

    A thin client over the command bus: it writes a ``start_capture`` row, waits
    (a fixed ``--seconds`` or until Ctrl-C / SIGTERM), then writes ``stop_capture``
    and ``end_session``. The running supervisor dispatches these and drives the mic;
    the worker then transcribes and publishes. This process holds no role lock -- it
    only enqueues rows into the shared store.

    Usage: ``escuchito-core record [--mic] [--device N] [--seconds S]``. ``--mic`` is the
    only source THIS COMMAND can request, and it is set explicitly in the payload rather
    than left implicit -- do not write "and is the default", which is the exact ambiguity
    that caused the 2026-07-29 incident: it is true of this command and FALSE of the
    ``CaptureRouter`` it enqueues into, where an unnamed source means the Omi.
    ``--device`` picks a PortAudio
    input index; ``--seconds`` auto-stops after S seconds instead of waiting for a
    signal.
    """
    import threading

    from . import commands, runtime
    from .capture.controller import SOURCE as MIC
    from .config import load as load_paths
    from .db import open_db

    device: Optional[int] = None
    seconds: Optional[float] = None
    tokens = iter(rest)
    for tok in tokens:
        if tok == "--mic":
            continue  # the only source this command can request; see the payload below
        if tok == "--device":
            device = int(next(tokens))
        elif tok == "--seconds":
            seconds = float(next(tokens))
        else:
            print(f"unknown record arg: {tok!r}\n"
                  "usage: escuchito-core record [--mic] [--device N] [--seconds S]",
                  file=sys.stderr)
            return 2

    paths = load_paths()
    # The record client may run before any supervisor/worker has created the state
    # dirs; ensure them so opening the shared store cannot fail on a missing home.
    paths.ensure_dirs()
    conn = open_db(paths.store)
    try:
        # `source` is REQUIRED, not decoration. CaptureRouter.start_capture routes on this
        # field and DEFAULTS TO THE DEVICE when one is available, because a tap on the
        # wearable must not open a mic session. This payload was written in Slice A when
        # the mic was the only source and so set no source at all; Slice B then added the
        # router and its device default, which silently turned `record --mic` into a
        # request for the Omi. Observed end to end 2026-07-29: the supervisor opened
        # device staging (`omi-*.wav`, 44 bytes, no audio) and no session or transcript was
        # ever produced, while driving the mic controller directly captured 4s and 128 KB
        # correctly. Anything that enqueues start_capture must say which source it means.
        payload = {"source": MIC}
        if device is not None:
            payload["device"] = device   # PortAudio INPUT INDEX, unrelated to the wearable
        commands.enqueue(conn, "start_capture", payload)
        wait_msg = (
            f"stopping in {seconds:.0f}s" if seconds is not None
            else "press Ctrl-C to stop"
        )
        print(
            f"recording (mic); the supervisor and worker must be running. {wait_msg}...",
            file=sys.stderr,
        )
        stop = threading.Event()
        runtime.install_stop_signals(stop)
        stop.wait(seconds)  # None waits until a signal sets the event

        commands.enqueue(conn, "stop_capture", None)
        commands.enqueue(conn, "end_session", None)
        print(
            "stopped; the worker will transcribe and publish the transcript shortly.",
            file=sys.stderr,
        )
        return 0
    finally:
        conn.close()


def run_quarantine(rest: List[str]) -> int:
    """The ``quarantine`` command: show withheld audio and how long it has left.

    Usage: ``escuchito-core quarantine [--reveal]``.
      (no args)  list gated and failed audio, each with the reason it was withheld
                 and how long it has been held.
      --reveal   print the two directory paths, to open or copy from.

    WHY THIS EXISTS AT ALL. Gated audio is deleted seven days after it is withheld
    (NFR-2 designed-exception (a)), and until the worker was wired to run that purge the
    deletion never happened. Wiring a deleter without a way to SEE what it will delete
    would have made an uncalibrated gate's false positive permanent and invisible: FR-9
    records its own thresholds as not yet calibrated, and plan task 31 is where a real
    number comes from. The seven days are only a safety margin if somebody can look
    inside them.

    THE TWO QUARANTINES HAVE DIFFERENT LIFETIMES and this reports both, because the
    difference is the thing a reader most needs and most easily assumes wrong. ``gated``
    is on a clock. ``failed`` is not: audio leaves it only by an explicit act, and no
    timer touches it.

    Read-only. Nothing here deletes, restores or publishes anything.
    """
    from .config import load as load_paths
    from .pipeline.quarantine import GATED_RETENTION, QuarantineKind, quarantine_dir
    from .pipeline.quarantine_recovery import DELETE_SUFFIX

    reveal = False
    for tok in rest:
        if tok == "--reveal":
            reveal = True
        else:
            print(f"unknown option: {tok!r}\nusage: escuchito-core quarantine [--reveal]",
                  file=sys.stderr)
            return 2

    paths = load_paths()
    # A GENUINELY READ-ONLY CONNECTION, opened here rather than through either helper.
    # `open_db` is connect + MIGRATE, so it upgrades the schema as a side effect of
    # looking. `connect` is milder and still not read-only: it runs
    # `PRAGMA journal_mode = WAL`, which persists, and its plain sqlite3.connect CREATES
    # an empty database when the store is absent. Both were tried on this path and both
    # were wrong for a command whose entire claim is that looking is safe.
    #
    # `mode=ro` issues no pragma, writes nothing, and raises rather than creating a file.
    # A store that is absent, locked or newer than this build still leaves the files on
    # disk worth listing, so the metadata is best-effort and its absence is REPORTED.
    reasons: dict = {}
    store_note = ""
    try:
        # `as_uri()`, not an f-string. A `?` anywhere in the configured path starts the
        # URI query string, so an interpolated `?mode=ro` stops being a parameter and the
        # connection silently falls back to read-write-CREATE against a truncated path.
        # ESCUCHITO_HOME takes an arbitrary path, so that is a configuration away.
        conn = sqlite3.connect(paths.store.resolve().as_uri() + "?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            # The two quarantines record their cause in DIFFERENT columns, and reading one
            # for both is why every failed file first printed "reason not recorded":
            # `withheld_reason` is the gate's verdict, `error` is what went wrong.
            for row in conn.execute(
                "SELECT media_path, status, error, withheld_reason FROM segments "
                "WHERE media_path IS NOT NULL"
            ):
                reason = (row["withheld_reason"] if row["status"] == "gated"
                          else row["error"])
                if reason:
                    reasons[row["media_path"]] = reason
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - listing files must survive an unreadable store
        store_note = f"  (could not read reasons from the store: {exc})"

    # UTC instants throughout, matching `purge_gated`. Local-time arithmetic disagrees
    # with it across a DST change, and a countdown that disagrees with the thing counting
    # down is worse than no countdown.
    now = datetime.now(timezone.utc)
    for kind, lifetime in ((QuarantineKind.GATED, GATED_RETENTION),
                           (QuarantineKind.FAILED, None)):
        directory = quarantine_dir(paths.home, kind, vault_root=paths.transcripts_dir)
        entries = sorted(directory.iterdir()) if directory.is_dir() else []
        # lstat, and transition artefacts SHOWN rather than hidden. `.reserved-*` and
        # `.partial-*` share this directory, and an old one means a transition never
        # resolved, which is exactly what a person looking here wants to know.
        files = [f for f in entries if not f.is_symlink() and f.is_file()]
        if lifetime is None:
            print(f"\nfailed/  {len(files)} file(s). Kept until you act; no timer."
                  f"{store_note}")
        else:
            print(f"gated/   {len(files)} file(s). Retention is "
                  f"{lifetime.days} days, and NOTHING enforces it yet, so these are "
                  "accumulating.")
        for f in files:
            held = now - datetime.fromtimestamp(f.lstat().st_mtime, tz=timezone.utc)
            hours = int(held.total_seconds() // 3600)
            age = f"{hours // 24}d{hours % 24}h"
            # Three artefact namespaces share this directory, and all three mean a
            # transition did not finish rather than a recording being held. Naming them
            # as recordings would misreport the state this command exists to report.
            if (f.name.startswith((".reserved-", ".partial-"))
                    or (f.name.startswith(".") and f.name.endswith(DELETE_SUFFIX))):
                print(f"  {f.name}  held {age}  UNRESOLVED TRANSITION, not a recording")
                continue
            reason = reasons.get(str(f), "reason not recorded")
            print(f"  {f.name}  held {age}")
            print(f"      {reason}")
        if reveal:
            print(f"  -> {directory}")
    if not reveal:
        print("\nRun with --reveal to print the folders, and copy anything you "
              "want to keep.")
    return 0


def run_stranded(rest: List[str]) -> int:
    """The ``stranded`` command: see and recover interrupted device pulls (FR-60).

    Usage: ``escuchito-core stranded [--recover FILE_TS] [--device ID]``.
      (no args)      list every stranded pull being held, with its deficit.
      --recover TS   publish that pull's surviving frames as a TRUNCATED session.

    THIS IS THE OPERATOR ACTION FR-60 OBLIGATION 3 REQUIRES, and until it existed the
    requirement was half shipped: the notification told the reader, in two languages, that
    the audio "can be recovered as a truncated transcript", and there was no way to ask
    for it. A promise with no handle is worse than silence, because it reads as a feature.

    IT IS NEVER AUTOMATIC, and that is the requirement rather than caution. A truncated
    recording published by the pipeline would be a transcript asserting a completeness it
    does not have, which is the failure the short-read guard exists to prevent. A person
    deciding "publish what survived of that meeting" is a different act, so it needs a
    person.

    NO RADIO AND NO LOCK. Everything here reads the staging directory and the store; the
    device is not touched and is usually not even present, which is the point. The bytes
    were consumed from it long ago.
    """
    from .capture.device_sync.pipeline import list_stranded, recover_stranded
    from .config import load as load_paths
    from .db import open_db

    usage = "usage: escuchito-core stranded [--recover FILE_TS] [--device ID]"
    device_id: Optional[str] = None
    recover_ts: Optional[int] = None

    # PARSE BEFORE OPENING ANYTHING, and never let a parse error escape as a traceback.
    # An earlier version read values with next(tokens) inside the loop and converted with
    # a bare int(), both OUTSIDE the try below, so `--recover` with no value raised
    # StopIteration and `--recover nope` raised ValueError: the operator handle for a
    # data-recovery path failed on routine typos, with a stack trace instead of the usage.
    index = 0
    while index < len(rest):
        tok = rest[index]
        if tok in ("--recover", "--device"):
            if index + 1 >= len(rest) or rest[index + 1].startswith("--"):
                print(f"{tok} needs a value\n{usage}", file=sys.stderr)
                return 2
            value = rest[index + 1]
            if tok == "--recover":
                try:
                    recover_ts = int(value)
                except ValueError:
                    print(f"--recover needs a whole number, got {value!r}\n{usage}",
                          file=sys.stderr)
                    return 2
            else:
                device_id = value
            index += 2
            continue
        print(f"unknown option: {tok!r}\n{usage}", file=sys.stderr)
        return 2

    paths = load_paths()
    conn = open_db(str(paths.store))
    try:
        if recover_ts is None:
            held = list_stranded(paths.staging_dir, device_id=device_id)
            if not held:
                print("No stranded pulls are being held.")
                return 0
            print(f"{len(held)} stranded pull(s) held:")
            for item in held:
                pct = ("?" if item.recovered_fraction is None
                       else f"{item.recovered_fraction * 100:.1f}%")
                frames = "unparseable" if not item.parseable_frames \
                    else f"{item.parseable_frames} frames"
                when = datetime.fromtimestamp(item.file_ts).astimezone()
                print(f"  file_ts {item.file_ts}  ({when:%Y-%m-%d %H:%M})  device "
                      f"{item.device_id}  {item.staged_bytes} of "
                      f"{item.expected_bytes} bytes ({pct}), {frames}")
                # DEVICE-QUALIFIED, ALWAYS. file_ts is namespaced by device precisely
                # because two devices can stamp the same second, so a command that omits
                # --device is a command that can recover a DIFFERENT device's pull. An
                # operator copies what is printed; print the whole thing.
                print(f"      escuchito-core stranded --recover {item.file_ts} "
                      f"--device {item.device_id}")
            print("\nNothing is published until you run one of those. These are never "
                  "purged on a timer.")
            return 0

        # RESOLVE THE DEVICE RATHER THAN DEFAULTING TO ONE. Defaulting to "default" here
        # while listing showed every device meant an operator could copy a timestamp
        # belonging to device B and, if "default" happened to hold that same second,
        # publish and DELETE the wrong recording.
        target = device_id
        if target is None:
            matches = [i for i in list_stranded(paths.staging_dir)
                       if i.file_ts == recover_ts]
            if not matches:
                print(f"cannot recover: no stranded pull with file_ts {recover_ts}",
                      file=sys.stderr)
                return 1
            if len({i.device_id for i in matches}) > 1:
                devices = ", ".join(sorted({i.device_id for i in matches}))
                print(f"cannot recover: file_ts {recover_ts} is held for more than one "
                      f"device ({devices}); name one with --device", file=sys.stderr)
                return 2
            target = matches[0].device_id
        session_id = recover_stranded(
            conn, paths.home / "audio", paths.staging_dir, _RECOVERED_DEVICE, recover_ts,
            device_id=target,
        )
        if session_id is None:
            print(f"file_ts {recover_ts} was already published; its staging is cleared.")
        else:
            print(f"Recovered file_ts {recover_ts} as session {session_id}. Its "
                  "transcript will say the recording is truncated, and by how much.")
        return 0
    except (ValueError, RuntimeError) as exc:
        # The two the recovery raises deliberately: no such stranded pull, and bytes that
        # failed their own integrity evidence. Both LEAVE the material untouched, so the
        # honest report is the message and a non-zero exit, not a traceback.
        print(f"cannot recover: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()


# The DeviceInfo a recovered session records, rebuilt WITHOUT the device.
#
# A stranded pull is recovered long after the fact, usually with the wearable in a drawer
# and certainly not connected, so the live DeviceInfo the drain would have used does not
# exist. Only ``codec_id`` has to be right, because the staged frames already ARE that
# codec and publish_file writes them losslessly; 21 is opus-fs320, verified on the CV1 in
# the Phase-0 spike and the only codec this app has ever pulled. ``name`` is genuinely
# unknown here and is left unknown rather than guessed.
_RECOVERED_DEVICE = SimpleNamespace(name=None, codec_id=21)


def run_claim(rest: List[str]) -> int:
    """The ``claim`` command: bind ONE physical Omi to this installation (task 22).

    Usage: ``escuchito-core claim [--list] [--release] [--timeout S]``.
      (no args)  scan, buzz each candidate strongest-signal-first, and claim the one
                 confirmed by a SINGLE tap on the device.
      --list     show the currently claimed device and exit (no radio use).
      --release  forget the claimed device (pairing only: no audio is touched).

    IT TAKES THE SUPERVISOR LOCK, and that is the point rather than an implementation
    detail: claiming connects, the wearable accepts ONE central at a time, and the
    supervisor holds that link whenever it runs. Competing for the radio would produce a
    confusing intermittent failure, so this refuses with a plain instruction instead.
    """
    from . import runtime
    from .capture.claim import ClaimAborted, claim_device, clear_claim, read_claim
    from .config import load as load_paths
    from .db import open_db

    confirm_timeout: Optional[float] = None
    mode = "claim"
    tokens = iter(rest)
    for tok in tokens:
        if tok == "--list":
            mode = "list"
        elif tok == "--release":
            mode = "release"
        elif tok == "--timeout":
            confirm_timeout = float(next(tokens))
        else:
            print(f"unknown claim arg: {tok!r}\n"
                  "usage: escuchito-core claim [--list] [--release] [--timeout S]",
                  file=sys.stderr)
            return 2

    paths = load_paths()
    paths.ensure_dirs()

    # --list and --release touch no radio, so they do not need the lock and are usable
    # while the daemon runs. Only the claim itself contends for the single central.
    if mode in ("list", "release"):
        conn = open_db(paths.store)
        try:
            if mode == "list":
                claimed = read_claim(conn)
                if claimed is None:
                    print("no device claimed; run 'escuchito-core claim' with the Omi "
                          "awake and off the phone app.")
                    return 1
                print(f"claimed: {claimed.name} ({claimed.address})")
                return 0
            had = clear_claim(conn)
            print("claim released." if had else "no device was claimed.")
            return 0
        finally:
            conn.close()

    try:
        lock_ctx = runtime.single_instance_lock(
            paths.lock_file(runtime.SUPERVISOR), role=runtime.SUPERVISOR
        )
    except runtime.AlreadyRunningError:
        print("the capture daemon is running and owns the device link (the Omi accepts "
              "one connection at a time). Stop it, then run claim again.", file=sys.stderr)
        return 2

    with lock_ctx:
        conn = open_db(paths.store)
        try:
            from .capture.omi_link import BleakOmiLink

            kwargs = {} if confirm_timeout is None else {"confirm_timeout_s": confirm_timeout}
            claimed = asyncio.run(
                claim_device(
                    conn,
                    lambda address: BleakOmiLink(paths.staging_dir, address=address),
                    on_progress=lambda msg: print(msg, file=sys.stderr),
                    **kwargs,
                )
            )
        except ClaimAborted as e:
            print(str(e), file=sys.stderr)
            return 1
        finally:
            conn.close()
    print(f"claimed {claimed.name} ({claimed.address})")
    return 0


# Roles that own state under the app-support root, and so may have a log FILE. ``cli`` is
# excluded deliberately: it calls neither ``config.load`` nor ``ensure_dirs``, so letting
# logging create ``{home}/logs/`` for it would manufacture a whole state tree from a
# mistyped ESCUCHITO_HOME -- the failure ``Paths.ensure_dirs`` explicitly refuses for
# transcripts_dir ("pre-creating it would silently manufacture a mistyped output folder
# before anyone noticed"). ``cli`` is a short-lived foreground client whose stderr the
# operator is already reading, so stderr-only costs it nothing.
STATEFUL_ROLES = ("app", "supervisor", "worker", "record", "claim")

# The roles that scan for Bluetooth devices through bleak: the supervisor (standby and
# capture), the app (pairing, recognising a second device, Empty pendant) and ``claim``.
# Each installs ``objc_memory``'s NSData fix before its first scan, because bleak reads
# every advertisement's data through the two NSData operations PyObjC 12.2.1 leaks.
BLE_ROLES = ("app", "supervisor", "claim")


def _install_logging(role: str) -> None:
    """Wire log handlers for this process, once, before the role runs.

    THIS IS THE ONLY INSTALL SITE for the roles ``main`` dispatches, and that is the point
    rather than a shortcut: one call here cannot be half-wired the way three calls in the
    individual ``run_*`` functions could, which is L17 in this project's lessons (a
    connect-time guard present on the daemon path and absent on the CLI one). See
    ``logsetup``'s choice 2 for the two honest limits on that claim -- the frozen binary
    does not exist yet, and ``asr/_probe_process`` spawns children that inherit no handlers.

    Only ``ConfigError`` is caught, and only to keep a configuration fault from surfacing as
    a logging failure. Nothing is silently absorbed: ``main`` catches the same error around
    the role and reports it with a clean message and exit code, which is what makes
    stderr-only logging here correct rather than a swallow. Catching bare ``Exception`` was
    wrong -- it would convert an ImportError or a PermissionError inside path resolution
    into "no file logging" and let the role run on.
    """
    from . import logsetup
    from .config import ConfigError
    from .config import load as load_paths

    paths = None
    if role in STATEFUL_ROLES:
        try:
            paths = load_paths()
        except ConfigError:
            # Reported by main, not here; stderr logging still gets installed so the
            # role's own lines are visible while it fails.
            paths = None
    logsetup.install(role, paths)


def main(argv: Optional[List[str]] = None) -> int:
    from .config import ConfigError

    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        print(USAGE, file=sys.stderr)
        return 2
    role, rest = argv[0], argv[1:]
    if role not in ROLES:
        # Rejected BEFORE logging is installed, so a typo cannot create a state directory
        # and a log file named after itself.
        print(f"unknown role: {role!r}\n{USAGE}", file=sys.stderr)
        return 2
    _install_logging(role)
    if role in BLE_ROLES:
        objc_memory.install_nsdata_buffer_fix()
    try:
        return _dispatch(role, rest)
    except ConfigError as exc:
        # The one error every stateful role raises identically, and the reason
        # _install_logging may have had to run without paths. Reported once, here, with an
        # exit code -- not as a raw traceback out of main, which is what it was before.
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2


def _dispatch(role: str, rest: List[str]) -> int:
    """Run ``role``. Every name in ``ROLES`` must have a branch here; the final ``raise``
    is what makes that a checkable property instead of a convention. An earlier version
    ended with an unconditional ``return run_cli(rest)``, so a role added to ``ROLES``
    without a branch silently spawned a JSON-RPC client at a core subprocess."""
    if role == "app":
        from .app_service import run_app
        return run_app(rest)
    if role == "supervisor":
        from .supervisor import run_supervisor
        return run_supervisor(rest)
    if role == "worker":
        from .worker import run_worker
        return run_worker(rest)
    if role == "record":
        return run_record(rest)
    if role == "claim":
        return run_claim(rest)
    if role == "stranded":
        return run_stranded(rest)
    if role == "quarantine":
        return run_quarantine(rest)
    if role == "cli":
        return run_cli(rest)
    raise AssertionError(
        f"role {role!r} is in ROLES but has no dispatch branch; add one here rather than "
        f"letting it fall through to another role's implementation"
    )


if __name__ == "__main__":
    raise SystemExit(main())
