"""JSON-RPC client side (plan task 33).

This runs inside the CLI process. It writes requests to the core's stdin and
reads framed responses AND server-pushed events from the core's stdout on a
background reader thread. Responses resolve the matching pending ``call``; events
land on a queue (and an optional callback) so the CLI can render live state
changes the supervisor/worker streams up.

The client is transport-agnostic: it takes a binary write stream (requests out)
and a binary read stream (frames in). ``over_process`` wires those to a spawned
core subprocess; tests wire them to a pair of ``os.pipe`` ends so the protocol
can be exercised without a subprocess.
"""
from __future__ import annotations

import itertools
import queue
import sys
import threading
from typing import Any, Callable, Dict, Optional

from . import protocol

EventCallback = Callable[[str, Optional[dict]], None]


class RpcChannelError(RuntimeError):
    """The framed channel went out of SYNC: a line arrived that was not a valid
    frame on a channel the stdout guard is supposed to keep clean. Deliberately
    DISTINCT from ``ConnectionError`` (an orderly close / core-not-connected) and
    from ``protocol.RpcError`` (the core ran the method and it failed), so a caller
    can tell "the wire corrupted mid-stream" from "core is gone" from "core ran my
    command and it errored". The offending bytes are written to stderr when this is
    raised (see ``RpcClient._read_loop``) so a production desync is debuggable."""


class _Pending:
    """One in-flight request: an Event the caller waits on, plus the slots the
    reader thread fills with the result or the exception to raise. ``exc`` is a
    GENERIC exception slot: it holds a remote ``RpcError``, or a transport
    exception (``ConnectionError``/``RpcChannelError``) set VERBATIM, and ``call``
    re-raises whatever is there without relabelling its type."""

    __slots__ = ("event", "result", "exc")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: Any = None
        self.exc: Optional[BaseException] = None


class RpcClient:
    def __init__(self, write_stream, read_stream, on_event: Optional[EventCallback] = None) -> None:
        self._write = write_stream
        self._read = read_stream
        self._write_lock = threading.Lock()
        self._ids = itertools.count(1)
        self._pending: Dict[int, _Pending] = {}
        self._pending_lock = threading.Lock()
        self._events: "queue.Queue[Dict[str, Any]]" = queue.Queue()
        self._on_event = on_event
        self._closed = threading.Event()
        self._reader = threading.Thread(target=self._read_loop, name="rpc-client-reader", daemon=True)
        self._reader.start()

    @classmethod
    def over_process(cls, proc, on_event: Optional[EventCallback] = None) -> "RpcClient":
        """Wrap a spawned core subprocess: requests go to its stdin, frames come
        from its stdout. The caller owns the process lifecycle."""
        return cls(proc.stdin, proc.stdout, on_event=on_event)

    # -- request/response ---------------------------------------------------

    def call(self, method: str, params: Optional[dict] = None, timeout: Optional[float] = 30.0) -> Any:
        """Send a request and block until its response arrives (or ``timeout``).
        Returns the result, or raises ``RpcError`` if the core reported an error,
        or ``ConnectionError`` if the channel closed first, or ``TimeoutError``."""
        if self._closed.is_set():
            raise ConnectionError("rpc channel is closed")
        req_id = next(self._ids)
        pending = _Pending()
        with self._pending_lock:
            self._pending[req_id] = pending
        self._send(protocol.make_request(req_id, method, params))
        if not pending.event.wait(timeout):
            with self._pending_lock:
                self._pending.pop(req_id, None)
            raise TimeoutError(f"rpc call {method!r} timed out after {timeout}s")
        if pending.exc is not None:
            # Re-raise VERBATIM: RpcError for a real remote failure, ConnectionError
            # for a closed channel, RpcChannelError for a desync. No laundering into
            # a generic RpcError -- the type is the caller's signal.
            raise pending.exc
        return pending.result

    def _send(self, msg: Dict[str, Any]) -> None:
        data = protocol.encode(msg)
        with self._write_lock:
            self._write.write(data)
            self._write.flush()

    # -- events -------------------------------------------------------------

    def next_event(self, timeout: Optional[float] = None) -> Dict[str, Any]:
        """Pop the next pushed event (``{"event","payload"}``), blocking up to
        ``timeout``. Raises ``queue.Empty`` if none arrives in time."""
        item = self._events.get(timeout=timeout)
        return item

    def drain_events(self) -> list:
        out = []
        while True:
            try:
                out.append(self._events.get_nowait())
            except queue.Empty:
                return out

    # -- reader thread ------------------------------------------------------

    def _read_loop(self) -> None:
        # We iterate raw lines here (rather than protocol.read_frames) so that on a
        # decode failure we still hold the offending bytes to surface them. A frame
        # is one newline-terminated line (see protocol); reassembly is the buffered
        # reader's job. NOTE (max-frame bound): the peer is a trusted local core, so
        # a single readline is allowed to be arbitrarily large; a hostile-peer size
        # cap is out of scope here (trusted local peer).
        corruption: Optional[BaseException] = None
        try:
            while True:
                raw = self._read.readline()
                if not raw:
                    break  # EOF -> orderly channel close
                if raw.strip() in (b"", ""):
                    continue  # a stray blank line is not a frame; skip it
                try:
                    msg = protocol.decode(raw)
                except protocol.ProtocolError as exc:
                    # A corrupt frame on a channel the guard is supposed to keep
                    # clean is a real desync signal, NOT an ordinary close. Capture
                    # the offending bytes to stderr so the desync is debuggable, then
                    # stop reading and fail pending calls with a DISTINCT corruption
                    # error (RpcChannelError, not the channel-closed ConnectionError)
                    # so the caller can tell "the wire went out of sync" from "core is
                    # gone". Do not silently drop the corrupt frame.
                    sys.stderr.write(
                        f"rpc-client: protocol desync, dropping reader "
                        f"({exc}); offending bytes: {raw!r}\n"
                    )
                    sys.stderr.flush()
                    corruption = RpcChannelError(f"rpc channel corrupted: {exc}")
                    break
                mtype = msg.get("type")
                if mtype == protocol.RESPONSE:
                    self._resolve(msg)
                elif mtype == protocol.EVENT:
                    ev = {"event": msg.get("event"), "payload": msg.get("payload")}
                    self._events.put(ev)
                    if self._on_event is not None:
                        try:
                            self._on_event(ev["event"], ev["payload"])
                        except Exception:  # noqa: BLE001 - a bad callback must not kill the reader
                            pass
                # requests inbound to a client are not expected; ignore.
        finally:
            # A desync fails calls with RpcChannelError; a plain EOF fails them with
            # ConnectionError. Both are set VERBATIM by _fail_all so call() re-raises
            # the true type.
            self._fail_all(
                corruption if corruption is not None else ConnectionError("rpc channel closed")
            )
            # The reader thread is the sole user of the read stream; close it here
            # (at EOF) so the fd does not leak. Safe: no other thread touches it.
            try:
                self._read.close()
            except (OSError, ValueError):
                pass

    def join(self, timeout: Optional[float] = None) -> bool:
        """Wait for the reader thread to finish (it ends at read EOF). Returns True
        if it has stopped. Used by callers/tests that want deterministic teardown."""
        self._reader.join(timeout)
        return not self._reader.is_alive()

    def _resolve(self, msg: Dict[str, Any]) -> None:
        req_id = msg.get("id")
        with self._pending_lock:
            pending = self._pending.pop(req_id, None)
        if pending is None:
            return  # response to an unknown/late id: drop it.
        if "error" in msg:
            err = msg["error"] or {}
            pending.exc = protocol.RpcError(
                err.get("code", protocol.ERROR_INTERNAL), err.get("message", "unknown error"),
                err.get("data"))
        else:
            pending.result = msg.get("result")
        pending.event.set()

    def _fail_all(self, exc: BaseException) -> None:
        """Fail every in-flight call with ``exc`` set VERBATIM. ``exc`` is the true
        transport exception (``ConnectionError`` on an orderly close, or
        ``RpcChannelError`` on a desync); it is NOT relabelled into a generic
        ``RpcError``, so a caller can distinguish "core is gone / not connected"
        from "core ran my command and it failed" (a real remote ``RpcError`` only
        ever comes back through ``_resolve``, never here)."""
        self._closed.set()
        with self._pending_lock:
            pendings = list(self._pending.values())
            self._pending.clear()
        for pending in pendings:
            pending.exc = exc
            pending.event.set()

    def close(self) -> None:
        """Stop the client. Closes the write stream so the core sees EOF on stdin
        and its ``serve_forever`` returns. The reader thread ends at read EOF."""
        self._closed.set()
        try:
            self._write.close()
        except (OSError, ValueError):
            pass
