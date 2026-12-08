"""One call of the summary helper: Apple's on-device model on one piece of text (SUM-1).

The helper is ``build/summarize.swift``, bundled as ``bin/escuchito-summarize``
(``review.helper_path``). It reads ``{"text", "language"}`` on stdin and writes one JSON
object on stdout: ``title``, ``summary``, ``topics`` and ``participants``; on a failure,
exit 1 with ``error``, ``kind`` and, for an unavailable model, ``reason``. ``call`` sorts
every outcome that is not a summary into one of three exceptions (SUM-2, SUM-5):

* ``Filtered``: the helper says ``kind: filtered`` (the filter blocked the piece, or
  the model refused it);
* ``Unavailable``: the helper says ``kind: unavailable``, or it cannot be started;
* ``NotSummarised``: anything else: the time limit, a crash, an answer that is not a
  whole reply (``checked``), or an error of another kind or of none. A helper that does
  not say ``kind``, or says it outside the failure envelope (exit 1 with a non-empty
  string ``error``), is never taken for a filter.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess

# Every call has this limit (SUM-5; 0.2.10's was 300 seconds, ``review.py:231``). The
# slowest successful call measured on 2026-11-18 took 36 seconds.
TIME_LIMIT_S = 60


class Failure(Exception):
    """The piece has no summary from this call."""


class Filtered(Failure):
    """The model's filter blocked the piece, or the model refused it (SUM-5)."""


class NotSummarised(Failure):
    """The call ran out of time or failed for any other reason (SUM-5)."""


class Unavailable(Failure):
    """The model cannot be used at all (SUM-2): Apple Intelligence is off or unsupported,
    its model is not ready, or the helper cannot start. ``reason`` is a code:
    ``deviceNotEligible``, ``appleIntelligenceNotEnabled``, ``modelNotReady`` or
    ``assetsUnavailable`` from the helper, ``helperMissing`` from here, or empty."""

    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


def call(text, language, *, helper, timeout=TIME_LIMIT_S):
    """Run the helper once on ``text`` and return its checked answer (``checked``).

    The helper runs in its own process group: at the time limit the whole group is
    killed, so nothing it started can hold the call open or outlive it."""
    try:
        proc = subprocess.Popen([str(helper)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError as exc:
        raise Unavailable("helperMissing", f"the summary helper cannot start: {exc.strerror}") from None
    try:
        out, _ = proc.communicate(json.dumps({"text": text, "language": language}).encode("utf-8"),
                                  timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill(proc)
        raise NotSummarised(f"no answer within {timeout} seconds") from None
    try:   # the helper writes UTF-8 whatever the locale; a decode error is a ValueError too
        answer = json.loads(out.decode("utf-8"))
    except ValueError:
        raise NotSummarised(f"the helper exited {proc.returncode} without an answer") from None
    if not isinstance(answer, dict):
        raise NotSummarised("the helper's answer is not an object")
    if "error" in answer or proc.returncode:
        error = answer.get("error")
        message = str(error or f"the helper exited {proc.returncode}")[:300]
        # Sorted by ``kind`` only in the helper's own failure envelope: exit 1 with a
        # non-empty ``error`` text. Any other failure reply is a broken helper's.
        envelope = proc.returncode == 1 and isinstance(error, str) and error.strip()
        if envelope and answer.get("kind") == "filtered":
            raise Filtered(message)
        if envelope and answer.get("kind") == "unavailable":
            raise Unavailable(str(answer.get("reason") or ""), message)
        raise NotSummarised(message)
    return checked(answer)


def _kill(proc):
    if hasattr(os, "killpg"):
        try:
            os.killpg(proc.pid, signal.SIGKILL)  # the group's id is the helper's pid
        except ProcessLookupError:
            pass
    else:
        proc.kill()
    proc.communicate()


def checked(answer):
    """``answer`` if it is a whole reply, else ``NotSummarised``, for that piece only: a
    non-empty ``summary``, a string ``title``, ``topics`` a list of strings, and
    ``participants`` a list of objects each with a string ``name`` and ``evidence``. A
    merging call, a test's stand-in for ``call`` and a piece's answer kept in the record
    are checked the same way (``summary_analysis``)."""
    if not isinstance(answer, dict) or not isinstance(answer.get("summary"), str) or not answer["summary"].strip():
        raise NotSummarised("the summary was empty or invalid")
    if not isinstance(answer.get("title"), str):
        raise NotSummarised("the title was not text")
    topics, participants = answer.get("topics"), answer.get("participants")
    if not isinstance(topics, list) or not all(isinstance(topic, str) for topic in topics):
        raise NotSummarised("the topics were not a list of text")
    if not isinstance(participants, list) or not all(
            isinstance(p, dict) and isinstance(p.get("name"), str) and isinstance(p.get("evidence"), str)
            for p in participants):
        raise NotSummarised("the participants were not a list of names with evidence")
    return answer
