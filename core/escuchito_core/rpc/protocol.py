"""Line-delimited JSON-RPC framing (plan task 33).

The wire format is one JSON object per line, newline-framed: every message is
``json.dumps(obj)`` followed by a single ``\\n``. ``json.dumps`` escapes any
newline inside a string value (``"a\\nb"`` becomes the six characters
``"a\\nb"``) and never emits a bare newline of its own, so the terminating
``\\n`` is an unambiguous frame boundary: a reader can split on ``\\n`` and parse
each piece independently. This is deliberately the SAME framing V1 proved out;
the crux of task 33 is not the framing but keeping the framed channel clean of
stray stdout (see ``server.install_stdout_guard``).

Three message shapes travel over the one channel:

- request  ``{"type":"request","id":<int>,"method":<str>,"params":<obj|null>}``
- response ``{"type":"response","id":<int>,"result":<any>}`` OR
           ``{"type":"response","id":<int>,"error":{"code","message","data"}}``
- event    ``{"type":"event","event":<str>,"payload":<obj|null>}``

Events are SERVER-INITIATED and carry no id: the supervisor/worker pushes state
changes (projected from the ``events`` table: failover_offer, naming_prompt,
publish_done, ...) to the CLI without a preceding request. Requests and events
share the channel, so both the request/response path and the event-push path go
through one write lock on the server side to keep frames from interleaving.
"""
from __future__ import annotations

import json
from typing import Any, Dict, Iterator, Optional

REQUEST = "request"
RESPONSE = "response"
EVENT = "event"

# JSON-RPC-flavoured error codes. Kept small and local; the transport only needs
# a stable code for "the request shape was bad", "the method does not exist", and
# "the method blew up".
ERROR_INVALID_REQUEST = -32600
ERROR_METHOD_NOT_FOUND = -32601
ERROR_INTERNAL = -32603


class ProtocolError(ValueError):
    """A line on the wire was not a well-formed frame (bad JSON, or not an object,
    or missing the discriminating ``type``). Raised by ``decode``; the reader
    surfaces it rather than silently dropping a corrupt frame."""


class RpcError(RuntimeError):
    """A response carried an ``error`` object. Raised to the caller of a request
    so a remote failure is a local exception, not a silently-None result."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message
        self.data = data


def encode(msg: Dict[str, Any]) -> bytes:
    """Serialise one message to a single framed line of UTF-8 bytes.

    ``ensure_ascii=False`` keeps non-ASCII (the Spanish-first floor: accents, etc.)
    as real UTF-8 rather than ``\\uXXXX`` escapes; ``separators`` drops incidental
    whitespace. Neither the compact form nor UTF-8 can introduce a bare newline, so
    exactly one ``\\n`` terminates exactly one frame.
    """
    line = json.dumps(msg, ensure_ascii=False, separators=(",", ":"))
    return (line + "\n").encode("utf-8")


def decode(line: bytes | str) -> Dict[str, Any]:
    """Parse one framed line back to a message dict. Tolerates a trailing newline
    and surrounding whitespace. Raises ``ProtocolError`` on anything that is not a
    JSON object carrying a known ``type``."""
    if isinstance(line, (bytes, bytearray)):
        text = line.decode("utf-8")
    else:
        text = line
    text = text.strip()
    if not text:
        raise ProtocolError("empty line is not a frame")
    try:
        obj = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ProtocolError(f"line is not valid JSON: {exc}") from exc
    if not isinstance(obj, dict):
        raise ProtocolError(f"frame must be a JSON object, got {type(obj).__name__}")
    if obj.get("type") not in (REQUEST, RESPONSE, EVENT):
        raise ProtocolError(f"frame has unknown type: {obj.get('type')!r}")
    return obj


def make_request(req_id: int, method: str, params: Optional[dict] = None) -> Dict[str, Any]:
    return {"type": REQUEST, "id": req_id, "method": method, "params": params}


def make_response(req_id: int, result: Any) -> Dict[str, Any]:
    return {"type": RESPONSE, "id": req_id, "result": result}


def make_error(req_id: int, code: int, message: str, data: Any = None) -> Dict[str, Any]:
    return {"type": RESPONSE, "id": req_id, "error": {"code": code, "message": message, "data": data}}


def make_event(event: str, payload: Optional[dict] = None) -> Dict[str, Any]:
    return {"type": EVENT, "event": event, "payload": payload}


def read_frames(stream) -> Iterator[Dict[str, Any]]:
    """Yield decoded messages from a binary, line-buffered stream until EOF.

    ``stream.readline()`` returns a whole line including its ``\\n`` (or ``b""`` at
    EOF), so frame reassembly is the buffered reader's job, not ours. A blank line
    (bare ``\\n``) is skipped rather than raised on, so a stray newline does not
    kill the stream; any other malformed content raises ``ProtocolError`` to the
    caller, which decides whether to keep reading.
    """
    while True:
        raw = stream.readline()
        if not raw:
            return  # EOF
        if raw.strip() in (b"", ""):
            continue
        yield decode(raw)
