"""Line-delimited JSON-RPC transport between the CLI client and the
supervisor/worker (plan task 33).

The core is one frozen binary role-switched by argv. The ``cli`` role is a thin
client; the ``supervisor``/``worker`` roles host the work and stream state up.
This package is the wire between them:

- ``protocol`` -- newline-framed JSON message encode/decode and message shapes.
- ``server``   -- the server side plus the fd-1 stdout guard (``install_stdout_guard``)
                  that keeps a hostile stdout (cold model download + numba warmup)
                  from ever corrupting the framed channel.
- ``client``   -- the client side: request/response plus a queue of server-pushed
                  events.

See ``server.install_stdout_guard`` for the fd choreography that is the crux of
this task.
"""
from __future__ import annotations

from .client import RpcChannelError, RpcClient
from .protocol import (
    ProtocolError,
    RpcError,
    decode,
    encode,
    make_error,
    make_event,
    make_request,
    make_response,
)
from .server import RpcServer, StdoutGuard, install_stdout_guard

__all__ = [
    "ProtocolError",
    "RpcError",
    "RpcChannelError",
    "RpcClient",
    "RpcServer",
    "StdoutGuard",
    "install_stdout_guard",
    "decode",
    "encode",
    "make_error",
    "make_event",
    "make_request",
    "make_response",
]
