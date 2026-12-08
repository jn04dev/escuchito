"""JSON-RPC transport tests (plan task 33): framing, request/response, pushed
events, and the fd-1 dup2 stdout guard. Stdlib ``unittest``, no third-party deps.

V9 INTEGRATION IS DEFERRED. The full V9 "hostile stdout" acceptance exercises a
REAL cold HuggingFace model download plus a numba JIT warmup, both of which spew
to stdout while the worker streams framed JSON-RPC. That exercise needs the mlx
ASR dependencies, which are NOT installed until plan task 15. Until they land,
``HostileStdoutGuardTests`` below is its STAND-IN: it spawns a child that writes
framed responses/events on the protocol fd while simultaneously spamming raw
bytes / ``print`` / direct ``os.write(1, ...)`` at fd 1 (the same shapes numba and
HF emit), and proves the client still receives only well-formed frames and the
stray stdout was physically diverted off the protocol channel. When task 15 adds
mlx, the real cold-download+warmup integration should be added alongside this
simulation, not in place of it.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

import escuchito_core
from escuchito_core.rpc import protocol
from escuchito_core.rpc.client import RpcChannelError, RpcClient
from escuchito_core.rpc.server import RpcServer, install_stdout_guard


# ---------------------------------------------------------------------------
# protocol framing
# ---------------------------------------------------------------------------
class ProtocolFramingTests(unittest.TestCase):
    def test_encode_is_one_newline_terminated_line(self):
        blob = protocol.encode(protocol.make_request(1, "m", {"k": "v"}))
        self.assertTrue(blob.endswith(b"\n"))
        self.assertEqual(blob.count(b"\n"), 1)  # exactly one frame boundary

    def test_embedded_newline_in_a_value_is_escaped_not_a_boundary(self):
        # A string value containing a newline must not create a second frame line.
        blob = protocol.encode(protocol.make_event("naming_prompt", {"text": "line1\nline2"}))
        self.assertEqual(blob.count(b"\n"), 1)  # only the terminator
        back = protocol.decode(blob)
        self.assertEqual(back["payload"]["text"], "line1\nline2")

    def test_round_trip_all_message_kinds(self):
        for msg in (
            protocol.make_request(7, "set_title", {"t": "x"}),
            protocol.make_response(7, {"ok": True}),
            protocol.make_error(7, protocol.ERROR_INTERNAL, "boom", {"why": "test"}),
            protocol.make_event("publish_done", {"session": 3}),
        ):
            self.assertEqual(protocol.decode(protocol.encode(msg)), msg)

    def test_non_ascii_survives(self):
        blob = protocol.encode(protocol.make_event("naming_prompt", {"t": "Sesión de café"}))
        self.assertEqual(protocol.decode(blob)["payload"]["t"], "Sesión de café")

    def test_decode_rejects_garbage(self):
        for bad in (b"not json at all\n", b"[1,2,3]\n", b'{"type":"nope"}\n', b"   \n"):
            with self.assertRaises(protocol.ProtocolError):
                protocol.decode(bad)

    def test_read_frames_skips_blank_lines_and_stops_at_eof(self):
        import io
        stream = io.BytesIO(
            protocol.encode(protocol.make_event("a", None))
            + b"\n"  # a stray blank line, must be skipped not raised
            + protocol.encode(protocol.make_event("b", None))
        )
        got = [m["event"] for m in protocol.read_frames(stream)]
        self.assertEqual(got, ["a", "b"])


# ---------------------------------------------------------------------------
# in-process request/response + events over a pair of os.pipe transports
# ---------------------------------------------------------------------------
class _ConnectedPair:
    """Wire a server and client through two pipes, server run on a thread. No
    subprocess and no fd-1 games here, so these tests are deterministic and fast;
    the fd-1 guard is proven separately (it needs a real process to own fd 1)."""

    def __init__(self, register):
        c2s_r, self.c2s_w = os.pipe()   # client -> server (requests)
        self.s2c_r, s2c_w = os.pipe()   # server -> client (responses + events)
        self._s2c_w = s2c_w
        self.server = RpcServer(os.fdopen(c2s_r, "rb", buffering=0), s2c_w)
        register(self.server)
        self.client = RpcClient(
            os.fdopen(self.c2s_w, "wb", buffering=0),
            os.fdopen(self.s2c_r, "rb", buffering=0),
        )
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def close(self):
        self.client.close()          # closes the request stream -> server sees EOF
        self._thread.join(timeout=5)
        try:
            os.close(self._s2c_w)    # server never owns/closes its out_fd
        except OSError:
            pass
        self.client.join(timeout=5)  # client reader hits EOF and closes its read stream


class RpcRoundTripTests(unittest.TestCase):
    def test_request_response(self):
        pair = _ConnectedPair(lambda s: s.register("echo", lambda p: {"echo": p}))
        try:
            self.assertEqual(pair.client.call("echo", {"a": 1}), {"echo": {"a": 1}})
        finally:
            pair.close()

    def test_unknown_method_is_an_error(self):
        pair = _ConnectedPair(lambda s: None)
        try:
            with self.assertRaises(protocol.RpcError) as cm:
                pair.client.call("does_not_exist", None)
            self.assertEqual(cm.exception.code, protocol.ERROR_METHOD_NOT_FOUND)
        finally:
            pair.close()

    def test_handler_exception_becomes_rpc_error_not_a_crash(self):
        def boom(_):
            raise ValueError("kaboom")

        pair = _ConnectedPair(lambda s: s.register("boom", boom))
        try:
            with self.assertRaises(protocol.RpcError) as cm:
                pair.client.call("boom", None)
            self.assertEqual(cm.exception.code, protocol.ERROR_INTERNAL)
            self.assertIn("kaboom", cm.exception.message)
            # the server survived: a second call still works
            pair.server.register("ping", lambda _: "pong")
            self.assertEqual(pair.client.call("ping", None), "pong")
        finally:
            pair.close()

    def test_server_pushed_events(self):
        def handler(server):
            def run(_):
                for k in range(3):
                    server.push_event("segment_transcribed", {"seq": k})
                return "done"
            server.register("run", run)

        pair = _ConnectedPair(handler)
        try:
            self.assertEqual(pair.client.call("run", None), "done")
            seqs = [pair.client.next_event(timeout=5)["payload"]["seq"] for _ in range(3)]
            self.assertEqual(seqs, [0, 1, 2])
        finally:
            pair.close()

    def test_response_and_concurrent_event_burst_do_not_interleave(self):
        # A coordinator-style thread pushes events while a request is answered. The
        # single write lock must keep every frame whole; the client must decode all
        # of them without a ProtocolError.
        started = threading.Event()

        def handler(server):
            def run(_):
                started.set()
                for k in range(200):
                    server.push_event("tick", {"n": k})
                return {"pushed": 200}
            server.register("run", run)

        pair = _ConnectedPair(handler)
        try:
            self.assertEqual(pair.client.call("run", None, timeout=10), {"pushed": 200})
            got = [pair.client.next_event(timeout=10)["payload"]["n"] for _ in range(200)]
            self.assertEqual(got, list(range(200)))
        finally:
            pair.close()

    def test_large_frame_survives_partial_writes(self):
        # A frame far larger than PIPE_BUF (and a typical pipe buffer) forces the
        # server's os.write to short-write, exercising the write-until-drained loop.
        # If the loop dropped the tail, the client's line parser would desync and
        # either raise or return a truncated result. Round-tripping it whole proves
        # the partial-write handling.
        big = "x" * 500_000
        pair = _ConnectedPair(lambda s: s.register("big", lambda p: {"blob": big}))
        try:
            self.assertEqual(pair.client.call("big", None, timeout=10), {"blob": big})
        finally:
            pair.close()

    def test_call_times_out_when_no_response(self):
        pair = _ConnectedPair(lambda s: s.register("hang", lambda p: _forever()))
        try:
            with self.assertRaises(TimeoutError):
                pair.client.call("hang", None, timeout=0.3)
        finally:
            # unblock the hung handler thread so the server thread can exit
            _UNHANG.set()
            pair.close()


_UNHANG = threading.Event()


def _forever():
    _UNHANG.wait(5)
    return "eventually"


# ---------------------------------------------------------------------------
# exception-type fidelity: channel-close vs desync vs remote error must be
# distinguishable (not all laundered into one generic RpcError)
# ---------------------------------------------------------------------------
class _LooseClient:
    """A client wired to raw pipes with NOTHING serving them, so tests can drive
    the read channel by hand (close it, or inject bytes) with a call in flight."""

    def __init__(self):
        self._c2s_r, c2s_w = os.pipe()   # requests go here; nothing reads them
        s2c_r, self._s2c_w = os.pipe()   # we push bytes here to feed the reader
        self.client = RpcClient(
            os.fdopen(c2s_w, "wb", buffering=0),
            os.fdopen(s2c_r, "rb", buffering=0),
        )

    def call_in_thread(self, errbox):
        def do_call():
            try:
                self.client.call("whatever", None, timeout=5)
            except BaseException as exc:  # noqa: BLE001 - capture the exact type
                errbox["exc"] = exc
        t = threading.Thread(target=do_call)
        t.start()
        # Wait until the call is registered pending before we perturb the channel.
        deadline = time.time() + 5
        while not self.client._pending and time.time() < deadline:
            time.sleep(0.005)
        return t

    def close(self):
        self.client.close()
        for fd in (self._c2s_r, self._s2c_w):
            try:
                os.close(fd)
            except OSError:
                pass


class RpcExceptionTypeTests(unittest.TestCase):
    def test_channel_close_with_call_in_flight_raises_connectionerror(self):
        # The channel closes (EOF) while a call is pending. call() must raise
        # ConnectionError VERBATIM -- "core is gone" -- not RpcError, which would
        # falsely read as "core ran my command and it failed".
        loose = _LooseClient()
        errbox = {}
        t = loose.call_in_thread(errbox)
        os.close(loose._s2c_w)  # server end goes away -> reader hits EOF
        loose._s2c_w = -1
        t.join(timeout=5)
        exc = errbox.get("exc")
        self.assertIsInstance(exc, ConnectionError)
        self.assertNotIsInstance(exc, protocol.RpcError)
        loose.close()

    def test_desync_fails_pending_with_channel_error_and_logs_bytes(self):
        # A corrupt (unframable) line arrives with a call in flight. call() must
        # raise RpcChannelError -- DISTINCT from both ConnectionError and RpcError --
        # and the offending bytes must be written to stderr for debuggability.
        loose = _LooseClient()
        errbox = {}
        t = loose.call_in_thread(errbox)
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            os.write(loose._s2c_w, b"this is not a valid frame\n")  # desync
            t.join(timeout=5)
        exc = errbox.get("exc")
        self.assertIsInstance(exc, RpcChannelError)
        self.assertNotIsInstance(exc, ConnectionError)
        self.assertNotIsInstance(exc, protocol.RpcError)
        stderr = buf.getvalue()
        self.assertIn("desync", stderr)
        self.assertIn("this is not a valid frame", stderr)
        loose.close()

    def test_remote_error_still_propagates_as_rpc_error(self):
        # The control case: a genuine remote failure stays an RpcError (not a
        # transport exception), so "the method ran and errored" remains its own class.
        def boom(_):
            raise ValueError("nope")

        pair = _ConnectedPair(lambda s: s.register("boom", boom))
        try:
            with self.assertRaises(protocol.RpcError) as cm:
                pair.client.call("boom", None)
            self.assertNotIsInstance(cm.exception, ConnectionError)
            self.assertNotIsInstance(cm.exception, RpcChannelError)
        finally:
            pair.close()


# ---------------------------------------------------------------------------
# per-request isolation: a malformed request shape or a non-serializable handler
# result must become an error frame, never tear down serve_forever (Fix A)
# ---------------------------------------------------------------------------
class RpcRequestIsolationTests(unittest.TestCase):
    """Drive the server with RAW frames (bypassing RpcClient, which only ever emits
    well-formed requests) so we can inject a hostile shape and prove the dispatch
    loop survives it and keeps serving."""

    def _server_on_pipes(self, register):
        c2s_r, c2s_w = os.pipe()   # client -> server (requests)
        s2c_r, s2c_w = os.pipe()   # server -> client (responses)
        server = RpcServer(os.fdopen(c2s_r, "rb", buffering=0), s2c_w)
        register(server)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        reader = os.fdopen(s2c_r, "rb", buffering=0)
        self.addCleanup(self._teardown, c2s_w, s2c_w, reader, t)
        return c2s_w, reader

    def _teardown(self, c2s_w, s2c_w, reader, t):
        for fd in (c2s_w, s2c_w):
            try:
                os.close(fd)
            except OSError:
                pass
        t.join(timeout=5)
        try:
            reader.close()
        except OSError:
            pass

    @staticmethod
    def _send_raw(c2s_w, obj):
        os.write(c2s_w, (json.dumps(obj) + "\n").encode("utf-8"))

    @staticmethod
    def _read_frame(reader):
        return protocol.decode(reader.readline())

    def test_non_string_method_errors_and_loop_survives(self):
        # method is an ARRAY: unhashable, so the pre-fix dict lookup TypeError'd out
        # of serve_forever and killed every pending RPC.
        c2s_w, reader = self._server_on_pipes(
            lambda s: s.register("echo", lambda p: {"echo": p}))
        self._send_raw(c2s_w, {"type": "request", "id": 1,
                               "method": ["not", "a", "string"], "params": None})
        resp = self._read_frame(reader)
        self.assertEqual(resp["id"], 1)
        self.assertIn("error", resp)
        self.assertEqual(resp["error"]["code"], protocol.ERROR_INVALID_REQUEST)
        # the loop survived: a subsequent well-formed request still works
        self._send_raw(c2s_w, {"type": "request", "id": 2, "method": "echo",
                               "params": {"a": 1}})
        resp2 = self._read_frame(reader)
        self.assertEqual(resp2["id"], 2)
        self.assertEqual(resp2["result"], {"echo": {"a": 1}})

    def test_non_serializable_result_errors_and_loop_survives(self):
        # A handler that returns a set (not JSON-serializable): the encode used to
        # happen OUTSIDE the per-request boundary, so it raised out of the loop.
        def register(s):
            s.register("bad", lambda p: {"a", "set", "is", "not", "json"})
            s.register("echo", lambda p: {"echo": p})

        c2s_w, reader = self._server_on_pipes(register)
        self._send_raw(c2s_w, {"type": "request", "id": 1, "method": "bad",
                               "params": None})
        resp = self._read_frame(reader)
        self.assertEqual(resp["id"], 1)
        self.assertIn("error", resp)
        self.assertEqual(resp["error"]["code"], protocol.ERROR_INTERNAL)
        # the loop survived: a subsequent request whose result IS serializable works
        self._send_raw(c2s_w, {"type": "request", "id": 2, "method": "echo",
                               "params": 7})
        resp2 = self._read_frame(reader)
        self.assertEqual(resp2["id"], 2)
        self.assertEqual(resp2["result"], {"echo": 7})


# ---------------------------------------------------------------------------
# stdout guard flush ordering: pre-guard buffered stdout must land in the sink,
# never as a prefix on the first protocol frame (Fix B)
# ---------------------------------------------------------------------------
class StdoutGuardFlushOrderTests(unittest.TestCase):
    def _child_env(self):
        core_dir = Path(escuchito_core.__file__).resolve().parent.parent  # the `core/` dir
        env = dict(os.environ)
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = str(core_dir) + (os.pathsep + existing if existing else "")
        return env

    def test_pre_guard_buffered_stdout_does_not_prefix_first_frame(self):
        sink = Path(_mkgarbage())
        try:
            proc = subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()),
                 "flush-order-child", str(sink)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=self._child_env(),
            )
            first_line = proc.stdout.readline()  # the first (and only) protocol frame
            proc.stdin.close()
            proc.stdout.close()
            self.assertEqual(proc.wait(timeout=10), 0)

            # The buffered pre-guard noise must NOT have prefixed the frame...
            self.assertNotIn(b"PRE_GUARD_NOISE", first_line)
            frame = protocol.decode(first_line)  # ...and the frame parses cleanly
            self.assertEqual(frame["event"], "ready")

            # ...it must instead have drained into the divert sink.
            self.assertIn(b"PRE_GUARD_NOISE", sink.read_bytes())
        finally:
            try:
                sink.unlink()
            except FileNotFoundError:
                pass


# ---------------------------------------------------------------------------
# run_cli exit-code contract (previously entirely untested)
# ---------------------------------------------------------------------------
def _core_dir() -> Path:
    return Path(escuchito_core.__file__).resolve().parent.parent  # the `core/` dir


@contextlib.contextmanager
def _env(**overrides):
    """Temporarily set/clear os.environ keys (value None deletes the key), then
    restore. run_cli spawns its core with the inherited environment, so this steers
    the child's import path and the RPC-command override."""
    saved = {k: os.environ.get(k) for k in overrides}
    try:
        for k, v in overrides.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        yield
    finally:
        for k, old in saved.items():
            if old is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = old


class RunCliTests(unittest.TestCase):
    def _pythonpath(self):
        core = str(_core_dir())
        existing = os.environ.get("PYTHONPATH", "")
        return core + (os.pathsep + existing if existing else "")

    def test_dev_path_is_now_a_live_rpc_client_without_worker_side_effects(self):
        from escuchito_core.cli import run_cli, CORE_RPC_CMD_ENV
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            buf = io.StringIO()
            with _env(PYTHONPATH=self._pythonpath(), ESCUCHITO_HOME=str(home),
                      ESCUCHITO_TRANSCRIPTS_DIR=str(Path(tmp) / "tx"),
                      **{CORE_RPC_CMD_ENV: None}):
                with contextlib.redirect_stdout(buf):
                    self.assertEqual(run_cli(["ping"]), 0)
                self.assertIn('"ok": true', buf.getvalue())
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    self.assertEqual(run_cli(["some_method"]), 1)
                self.assertIn("no such method", err.getvalue())
            self.assertFalse((home / "locks/worker.lock").exists())
            self.assertFalse((home / "locks/supervisor.lock").exists())

    def test_remote_rpc_error_returns_1(self):
        # A real core is wired via the RPC-command override; its handler raises, so a
        # genuine remote RpcError comes back. run_cli must report it as a core error
        # -> exit 1 (NOT the "not yet wired" 3).
        from escuchito_core.cli import run_cli, CORE_RPC_CMD_ENV

        child = f"{sys.executable} {Path(__file__).resolve()} rpc-error-child"
        buf = io.StringIO()
        with _env(PYTHONPATH=self._pythonpath(), **{CORE_RPC_CMD_ENV: child}):
            with contextlib.redirect_stderr(buf):
                rc = run_cli(["blow_up"])
        self.assertEqual(rc, 1)
        self.assertIn("core error", buf.getvalue())


# ---------------------------------------------------------------------------
# stdout guard: stray fd-1 writes default to stderr (fd 2), never /dev/null,
# and close() never takes fd 2 down
# ---------------------------------------------------------------------------
class StdoutGuardDefaultTests(unittest.TestCase):
    def test_default_divert_is_stderr_and_close_keeps_fd2(self):
        # install with no explicit sink: fd 1 must be repointed at fd 2, so a stray
        # stdout write is folded into stderr (visible) rather than lost to /dev/null.
        guard = install_stdout_guard()
        try:
            self.assertEqual(guard.divert_fd, 2)
        finally:
            guard.close(restore=True)  # put the test runner's stdout back
        # fd 2 must still be alive: close() must never have closed the borrowed
        # stderr reference. os.fstat raises OSError(EBADF) if it were closed.
        os.fstat(2)


# ---------------------------------------------------------------------------
# THE CRUX: fd-1 dup2 guard under a hostile stdout (V9 simulation)
# ---------------------------------------------------------------------------
class HostileStdoutGuardTests(unittest.TestCase):
    """Spawn a real child that installs the stdout guard, then writes framed
    JSON-RPC on the protocol fd WHILE a background thread spams fd 1 (stdout) with
    the exact byte shapes a cold HF download / numba warmup emit: raw bytes,
    ``print``, and direct ``os.write(1, ...)``. Prove the client reads ONLY
    well-formed frames and the spam was diverted off the protocol channel."""

    N_EVENTS = 300

    def _child_env(self):
        core_dir = Path(escuchito_core.__file__).resolve().parent.parent  # the `core/` dir
        env = dict(os.environ)
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = str(core_dir) + (os.pathsep + existing if existing else "")
        return env

    def test_hostile_stdout_never_corrupts_the_protocol_channel(self):
        with_garbage = Path(_mkgarbage())
        try:
            proc = subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()),
                 "hostile-child", str(with_garbage), str(self.N_EVENTS)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                env=self._child_env(),
            )
            client = RpcClient.over_process(proc)

            # 1. A request/response survives the hostile channel.
            result = client.call("burst", {"hello": "world"}, timeout=30)
            self.assertEqual(
                result, {"pushed": self.N_EVENTS, "ok": True, "echo": {"hello": "world"}})

            # 2. Every pushed event arrives, in order, well-formed. Any garbage that
            #    leaked into the channel would have raised ProtocolError in the
            #    reader (failing the call above) or corrupted one of these frames.
            seqs = []
            for _ in range(self.N_EVENTS):
                seqs.append(client.next_event(timeout=20)["payload"]["seq"])
            self.assertEqual(seqs, list(range(self.N_EVENTS)))

            # 3. No extra/garbage events snuck onto the channel.
            with self.assertRaises(queue.Empty):
                client.next_event(timeout=0.5)

            client.close()
            self.assertEqual(proc.wait(timeout=10), 0)

            # 4. PROVE the redirect: the stray fd-1 writes physically landed in the
            #    garbage sink, not the protocol pipe. The sink must contain the spam
            #    AND that spam must be non-framable (so had it reached the client it
            #    WOULD have desynced the parser -- which it did not).
            garbage = with_garbage.read_bytes()
            self.assertIn(b"COLD MODEL DOWNLOAD", garbage)
            self.assertIn(b"raw-numba-warmup-bytes", garbage)
            self.assertGreater(len(garbage), 1000)  # a real flood was diverted
            with self.assertRaises(protocol.ProtocolError):
                protocol.decode(garbage.splitlines()[0])  # the diverted noise is NOT a frame
        finally:
            try:
                with_garbage.unlink()
            except FileNotFoundError:
                pass


def _mkgarbage():
    import tempfile
    fd, path = tempfile.mkstemp(prefix="escuchito-rpc-garbage-", suffix=".log")
    os.close(fd)
    return path


# ---------------------------------------------------------------------------
# hostile child entry (run in a SUBPROCESS by the test above, never by unittest)
# ---------------------------------------------------------------------------
def _run_hostile_child(garbage_path: str, n_events: int) -> int:
    """Server side of the hostile-stdout simulation. Installs the fd-1 guard
    (diverting stray stdout into ``garbage_path``), then serves one ``burst``
    request whose handler floods stdout while pushing framed events, with an
    additional daemon thread hammering fd 1 for the whole run."""
    from escuchito_core.rpc.server import RpcServer

    garbage_fd = os.open(garbage_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    server, _guard = RpcServer.over_stdio(divert_to_fd=garbage_fd)
    os.close(garbage_fd)  # dup2 duplicated it onto fd 1; the original fd is redundant now

    stop = threading.Event()

    def spammer():
        # Every route a hostile library takes to stdout. All must hit fd 1 (now the
        # garbage sink), never the protocol fd.
        i = 0
        while not stop.is_set():
            os.write(1, b"raw-numba-warmup-bytes not-json {oops][\n")   # C-style direct write
            print(f"COLD MODEL DOWNLOAD {i % 100}% [########  ] resolving weights")
            sys.stdout.write("stray sys.stdout.write noise\n")
            sys.stdout.flush()
            i += 1

    hammer = threading.Thread(target=spammer, daemon=True)
    hammer.start()

    def burst(params):
        # Interleave framed event pushes with the concurrent stdout flood.
        for k in range(n_events):
            server.push_event("segment_transcribed", {"seq": k})
        return {"pushed": n_events, "ok": True, "echo": params}

    server.register("burst", burst)
    try:
        server.serve_forever()  # returns when the client closes stdin (EOF)
    finally:
        stop.set()
        hammer.join(timeout=2)
    return 0


def _run_flush_order_child(sink_path: str) -> int:
    """Fix B child. stdout (fd 1) is a pipe here, so Python block-buffers it: this
    ``print`` stays UNFLUSHED in the buffer. Then install the guard (diverting fd 1
    into ``sink_path``) and push exactly one frame on the protocol fd. If the guard
    flushed BEFORE repointing fd 1 (the old bug), this buffered noise would prefix
    the first frame on the protocol channel; with the corrected order it drains into
    the sink instead."""
    print("PRE_GUARD_NOISE must not prefix the first protocol frame", end="")
    # deliberately NO flush here

    from escuchito_core.rpc.server import RpcServer

    sink_fd = os.open(sink_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    server, _guard = RpcServer.over_stdio(divert_to_fd=sink_fd)
    os.close(sink_fd)  # dup2 duplicated it onto fd 1; the original fd is redundant now
    server.push_event("ready", {"n": 1})
    return 0


def _run_rpc_error_child() -> int:
    """A minimal real core for the run_cli remote-error test: install the guard,
    register a handler that raises, and serve until the client closes stdin. The
    raise comes back to the client as a remote RpcError."""
    from escuchito_core.rpc.server import RpcServer

    server, _guard = RpcServer.over_stdio()  # default divert -> fd 2 (stderr)

    def blow_up(_params):
        raise ValueError("intentional remote failure")

    server.register("blow_up", blow_up)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "hostile-child":
        raise SystemExit(_run_hostile_child(sys.argv[2], int(sys.argv[3])))
    if len(sys.argv) >= 2 and sys.argv[1] == "flush-order-child":
        raise SystemExit(_run_flush_order_child(sys.argv[2]))
    if len(sys.argv) >= 2 and sys.argv[1] == "rpc-error-child":
        raise SystemExit(_run_rpc_error_child())
    unittest.main()
