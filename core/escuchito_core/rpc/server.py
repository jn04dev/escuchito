"""JSON-RPC server side + the fd-1 stdout guard (plan task 33).

This runs inside the supervisor/worker process. It reads requests on stdin
(fd 0), dispatches them to registered handlers, and writes responses AND
server-initiated event pushes back to the CLI.

THE CRUX: the framed channel must survive a hostile stdout. The V9 concern is
concrete: a cold HuggingFace model download and the numba JIT warmup spew
progress bars and warnings straight to fd 1 (stdout), and any C library can
``write(1, ...)`` or ``printf`` without going through Python's ``sys.stdout``. If
the protocol were written to fd 1, one such stray byte would land between two
framed lines and desync the client's line parser. ``install_stdout_guard`` moves
the real protocol channel OFF fd 1 (onto a private duplicated fd) and then points
fd 1 at a harmless sink, so stray writes to stdout are physically incapable of
reaching the protocol reader. See that function for the exact fd choreography.
"""
from __future__ import annotations

import os
import sys
import threading
from typing import Any, Callable, Dict, Optional

from . import protocol

Handler = Callable[[Optional[dict]], Any]


class StdoutGuard:
    """Handle for the redirect ``install_stdout_guard`` set up. Holds the private
    protocol fd (a duplicate of the ORIGINAL stdout) and the fd stray writes were
    diverted onto, and can restore fd 1 on close. Restoration is best-effort and
    mainly for tests; the frozen worker keeps the guard for its whole life."""

    def __init__(self, protocol_fd: int, divert_fd: int, saved_stdout_fd: Optional[int]) -> None:
        self.protocol_fd = protocol_fd
        self.divert_fd = divert_fd
        self._saved_stdout_fd = saved_stdout_fd
        self._closed = False

    def close(self, restore: bool = False) -> None:
        if self._closed:
            return
        self._closed = True
        if restore and self._saved_stdout_fd is not None:
            # Put the original stdout back on fd 1 (tests that want their own
            # stdout back). Not used by the long-lived worker.
            os.dup2(self._saved_stdout_fd, 1)
            os.close(self._saved_stdout_fd)
            self._saved_stdout_fd = None
        # Close ONLY the private protocol duplicate. self.divert_fd is a borrowed
        # reference (fd 2 by default, or a caller-owned sink fd) and is DELIBERATELY
        # never closed here: closing fd 2 would take stderr down with it.
        try:
            os.close(self.protocol_fd)
        except OSError:
            pass


def install_stdout_guard(divert_to_fd: Optional[int] = None) -> StdoutGuard:
    """Make the framed protocol channel immune to stray writes to fd 1 (stdout).

    Fd choreography, in order:

    1. ``protocol_fd = os.dup(1)``. The process was started with fd 1 wired to the
       channel the CLI reads (the child's stdout pipe). Duplicating it gives us a
       SECOND, private fd that points at that SAME channel. This is the "real
       protocol channel is a duplicated fd" requirement: the server will only ever
       write frames here, and nothing else in the process knows this fd number.
    2. ``saved_stdout_fd = os.dup(1)``. A second duplicate of the ORIGINAL stdout,
       taken while fd 1 still points at it, so a test can later restore fd 1. The
       long-lived worker never restores.
    3. ``os.dup2(divert_fd, 1)``. Repoint fd 1 at a divert target BEFORE any flush.
       The DEFAULT is fd 2 (stderr): stray fd-1 writes fold into stderr, so an
       unforeseen fatal message a library prints ONLY to stdout stays visible in the
       log rather than vanishing down /dev/null. (numba/HF progress noise also lands
       in the log, which is acceptable.) A caller that truly wants silence passes an
       explicit sink fd (e.g. ``os.open(os.devnull, os.O_WRONLY)``). After this, EVERY
       writer that targets fd 1 -- Python ``print``, ``sys.stdout``, a C library's
       ``printf``, numba/HF progress -- writes to the divert target, NOT to the
       protocol channel. The redirect is at the file-descriptor level, below Python,
       which is why it also catches C code that never touches ``sys.stdout``.
    4. Flush ``sys.stdout``/``sys.stderr`` AFTER the redirect, never before. Fd 1 now
       points at the divert sink, so any bytes Python had buffered on stdout BEFORE
       the guard was installed drain into the SINK, not onto the protocol channel.
       Flushing first (the old ordering) pushed that pre-guard buffered output onto
       fd 1 while it still WAS the protocol channel, prefixing it to the first JSON
       frame and desyncing the client's line parser. Draining now also guarantees a
       later flush of the same buffer cannot strand stale bytes on the protocol fd.

    protocol_fd is marked non-inheritable so a later ``subprocess`` spawn in the
    worker cannot leak the raw protocol channel into a grandchild.

    Platform: POSIX (macOS/Linux), which is all the frozen core targets today
    (Windows runtime primitives land with plan task 54). ``os.dup``/``os.dup2``
    are POSIX fd operations; the Windows port routes the channel the same way
    behind this seam.
    """
    protocol_fd = os.dup(1)
    os.set_inheritable(protocol_fd, False)

    # Keep a copy of the ORIGINAL stdout so tests can restore fd 1; the worker never
    # restores. Duplicated now, while fd 1 still points at the original channel.
    saved_stdout_fd = os.dup(1)
    os.set_inheritable(saved_stdout_fd, False)

    if divert_to_fd is None:
        # Default: fold stray fd-1 writes into stderr (fd 2) so a fatal message a
        # library prints only to stdout is not silently lost. fd 2 is a borrowed
        # reference here -- StdoutGuard.close() never closes it (see StdoutGuard).
        os.dup2(2, 1)
        divert_fd = 2
    else:
        os.dup2(divert_to_fd, 1)
        divert_fd = divert_to_fd

    # Flush AFTER repointing fd 1: any pre-guard buffered stdout/stderr now drains
    # into the divert sink, never onto the protocol channel (see the choreography in
    # the docstring for why flush-before-redirect corrupts the first frame).
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except (ValueError, OSError):
            pass

    return StdoutGuard(protocol_fd=protocol_fd, divert_fd=divert_fd, saved_stdout_fd=saved_stdout_fd)


class RpcServer:
    """Reads requests from ``in_stream`` (binary), writes responses and events to
    ``out_fd`` (the guarded protocol fd). One write lock serialises all outbound
    frames so a response and an event pushed from another thread never interleave
    on the wire.
    """

    # TODO(task 54, Windows seam): take a write-callable instead of a raw out_fd, so
    # the Windows port can supply a non-fd frame sink (named pipe / socket) behind
    # the same interface without os.write. Out of scope for task 33 (POSIX-only).
    def __init__(self, in_stream, out_fd: int) -> None:
        self._in = in_stream
        self._out_fd = out_fd
        self._write_lock = threading.Lock()
        self._handlers: Dict[str, Handler] = {}
        self._stop = threading.Event()

    @classmethod
    def over_stdio(cls, divert_to_fd: Optional[int] = None) -> tuple["RpcServer", StdoutGuard]:
        """Build a server that reads requests on stdin and writes frames on a
        guarded duplicate of the original stdout. This is the real worker entry:
        call it FIRST, before importing/warming any model, so the guard is in place
        before the first hostile byte is emitted. Returns the server and the guard
        (keep the guard alive for the process's life)."""
        guard = install_stdout_guard(divert_to_fd)
        return cls(sys.stdin.buffer, guard.protocol_fd), guard

    def register(self, method: str, handler: Handler) -> None:
        self._handlers[method] = handler

    def _write(self, msg: Dict[str, Any]) -> None:
        """Encode ``msg`` and write the whole frame. Encoding a message we build
        ourselves (make_error / make_event) is always safe; encoding a HANDLER
        RESULT is not, which is why _dispatch encodes the result inside its own
        per-request boundary and calls ``_write_bytes`` directly for the send."""
        self._write_bytes(protocol.encode(msg))

    def _write_bytes(self, data: bytes) -> None:
        with self._write_lock:
            # os.write to the raw fd (not a buffered file object) so there is no
            # hidden buffer that could reorder frames relative to the lock, and no
            # chance of the frame being held past the lock release.
            #
            # os.write is only guaranteed atomic up to PIPE_BUF; a LARGE frame to a
            # backpressured reader can short-write (write fewer bytes than handed in),
            # which would leave a truncated line on the wire and desync the client's
            # line parser -- the exact failure this task exists to prevent. So loop
            # over a memoryview, accumulating the returned counts, until the whole
            # frame is out. Still under the write lock, so a concurrent event push
            # cannot interleave its bytes into the middle of this frame.
            #
            # A genuine transport failure here (OSError: broken pipe -- the CLI is
            # gone) is FATAL by design: it propagates out of serve_forever and stops
            # the server. It must never be caught and laundered into an error frame.
            view = memoryview(data)
            written = 0
            while written < len(data):
                written += os.write(self._out_fd, view[written:])

    def push_event(self, event: str, payload: Optional[dict] = None) -> None:
        """Send a server-initiated event to the client. Thread-safe: the
        coordinator thread can push while the request loop writes responses."""
        self._write(protocol.make_event(event, payload))

    @staticmethod
    def _scalar_id(req_id: Any) -> Any:
        """A usable correlation id is a JSON scalar (int/str) or None. A list/dict
        id cannot be echoed back and is degraded to None so a malformed request can
        still be answered (with an unroutable id) rather than crash the loop."""
        return req_id if (req_id is None or isinstance(req_id, (int, str))) else None

    def _dispatch(self, request: Dict[str, Any]) -> None:
        # Every method is answered here, on the read loop. A call that can take more than
        # a second submits a job (``escuchito_core.jobs``) and returns at once, so capture
        # and device controls are never kept waiting behind it (spec appendix B).
        req_id = self._scalar_id(request.get("id"))
        method = request.get("method")
        if not isinstance(method, str):
            # Malformed request shape: ``method`` is missing or not a string (e.g. an
            # array). The dict lookup on an unhashable method would raise TypeError
            # and tear down serve_forever, so validate BEFORE the lookup and answer
            # with an error frame instead.
            self._write(protocol.make_error(
                req_id, protocol.ERROR_INVALID_REQUEST,
                f"invalid request: method must be a string, got "
                f"{type(request.get('method')).__name__}"))
            return
        handler = self._handlers.get(method)
        if handler is None:
            self._write(protocol.make_error(
                req_id, protocol.ERROR_METHOD_NOT_FOUND, f"no such method: {method!r}"))
            return
        try:
            result = handler(request.get("params"))
            # Encode INSIDE the boundary: a handler that returns a non-JSON value
            # (bytes, Path, set, ...) makes protocol.encode raise, and that must
            # become an ERROR_INTERNAL frame, not an uncaught exception out of the
            # dispatch loop. Only the transport WRITE stays outside (see _write_bytes).
            frame = protocol.encode(protocol.make_response(req_id, result))
        except Exception as exc:  # noqa: BLE001 - a handler fault OR a non-serializable result is a remote error, not a server crash
            self._write(protocol.make_error(
                req_id, protocol.ERROR_INTERNAL, f"{type(exc).__name__}: {exc}"))
            return
        self._write_bytes(frame)

    def serve_forever(self) -> None:
        """Read framed requests until stdin closes (EOF) or ``stop`` is called.

        A malformed inbound line is answered with an error frame when it carries an
        id, else skipped, so one bad request never tears down the loop. EOF on
        stdin (the CLI went away) ends the loop cleanly.
        """
        try:
            for raw in _iter_lines(self._in):
                if self._stop.is_set():
                    break
                try:
                    msg = protocol.decode(raw)
                except protocol.ProtocolError:
                    # An unparseable inbound line: no id to answer to, so drop it. The
                    # OUTBOUND channel is what the guard protects; inbound noise on
                    # stdin is a separate, non-fatal concern.
                    continue
                if msg.get("type") == protocol.REQUEST:
                    self._dispatch(msg)
                # responses/events inbound are not expected on the server; ignore.
        finally:
            # Close the request stream we read from (we own it once serving ends).
            # The out_fd is NOT ours to close: it is the guard's protocol_fd (or a
            # caller-provided fd), owned by whoever installed it.
            try:
                self._in.close()
            except (OSError, ValueError):
                pass

    def stop(self) -> None:
        self._stop.set()


def _iter_lines(stream):
    """Yield raw lines from a binary stream until EOF. Split out so ``serve_forever``
    reads the same way ``protocol.read_frames`` does, without pre-decoding (the
    server needs to see decode errors per-line to skip them)."""
    while True:
        raw = stream.readline()
        if not raw:
            return
        yield raw
