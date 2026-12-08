"""One Empty pendant run, as a pure state machine (design rulings D52 and D58).

The person confirmed "Empty pendant" in Settings for one pendant. The run then deletes
every stored recording on it: DELETE index 0, wait for the one-byte reply, wait for the
count to settle (``COUNT_SETTLE_S``), read the storage status count again, and repeat
until the count is 0. The firmware refreshes its file list after each delete, so index 0
reaches every file (see ``protocol``).

Events in, actions out, the clock passed in: nothing here touches Bluetooth, a timer or
asyncio. ``empty_driver`` carries the actions out over a ``StorageSync`` for both routes
(the paired device through the supervisor, a recognised device from the app process).
It handles counts and status bytes only, never recording content, and it never starts by
itself: only ``Start``, sent once the person's confirmation has passed every check, does.

The rules are the iPhone app's after its fix round (``PendantEmptyRun.swift``), so the two
apps stop for the same reasons.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from typing import Optional

from . import protocol as p

# How long one delete may go unanswered. On stock 3.0.19 a delete that times out inside
# the firmware (its own wait is 30 s) leaves ``delete_in_flight`` set, and every later
# delete is silent until the pendant restarts (firmware map, "Cause 3: the in-flight
# latch"). So one silent delete ends the run.
REPLY_DEADLINE_S = 35.0
# How long one read of the storage status count may take, the wait for any read already
# out on the link included.
STATUS_DEADLINE_S = 10.0
# Reply 0: wait this long, then read the count. Stock 3.0.19 fetches the count the status
# read returns at most once every 2 s (storage.c:140-156); a read sooner gets the count from
# before the delete. 0.5 s of margin over those 2 s (coordinator ruling C17).
COUNT_SETTLE_S = 2.5
# Reply 9 (storage not ready): wait this long, read the count and try again ...
NOT_READY_WAIT_S = 30.0
# ... for at most this long in a row, the waits added up. A delete that succeeds (answered
# 0, or a count that fell) starts a new stretch.
NOT_READY_LIMIT_S = 600.0
# Reply 8 (index out of range): wait this long, then read the count once more. 0 is
# success; anything else ends the run.
OUT_OF_RANGE_WAIT_S = 3.0
# Answered deletes in a row after which the count has not fallen that end the run, so
# nothing loops for ever. A rise is "not fallen": deleting the file being recorded can
# start a new one (Hub plan P8, P11), so one rise is no error, but a count that keeps
# rising is.
EMPTY_COUNT_NOT_FALLING_LIMIT = 3
# A log line at every this many deletes.
LOG_EVERY = 10

REPLY_INDEX_OUT_OF_RANGE = 8

# Why a stopped run stopped, and what the person can do about it. The app words both.
NO_REPLY = "no_reply"
NOT_READY_TOO_LONG = "not_ready_too_long"
OUT_OF_RANGE_WITH_FILES = "out_of_range_with_files"
UNEXPECTED_REPLY = "unexpected_reply"
COUNT_NOT_FALLING = "count_not_falling"
STATUS_TIMEOUT = "status_timeout"
STATUS_READ_FAILED = "status_read_failed"
DELETE_REFUSED = "delete_refused"
WRITE_FAILED = "write_failed"
ADVICE = {
    NO_REPLY: "restart",          # switch the pendant off and on, then try again
    NOT_READY_TOO_LONG: "restart",
    OUT_OF_RANGE_WITH_FILES: "report",   # export the log and report this
    UNEXPECTED_REPLY: "report",
    COUNT_NOT_FALLING: "report",
    STATUS_TIMEOUT: "try_again",
    STATUS_READ_FAILED: "try_again",
    DELETE_REFUSED: "nothing_more",      # nothing more was deleted
    WRITE_FAILED: "try_again",
}


@dataclass(frozen=True)
class EmptyStatus:
    """Where a run stands, or how it ended. Codes only: the app translates them."""

    state: str = "idle"                 # idle | running | stopping | ended
    outcome: Optional[str] = None       # emptied | cancelled | link_lost | stopped
    reason: Optional[str] = None        # why a stopped run stopped (a code)
    reply: Optional[int] = None         # the last reply byte to a delete
    deleted: int = 0                    # first count less the last, never from replies
    remaining: Optional[int] = None     # the count at the last status read
    first_count: Optional[int] = None   # the count at the first status read
    delete_unanswered: bool = False     # ended with a delete sent and not answered
    started_at: Optional[float] = None
    ended_at: Optional[float] = None

    @property
    def active(self) -> bool:
        return self.state in ("running", "stopping")

    def to_dict(self) -> dict:
        """The fields, and the advice code for a stopped run's reason (``ADVICE``)."""
        return {**{k: getattr(self, k) for k in self.__dataclass_fields__},
                "advice": ADVICE.get(self.reason)}


class EmptyConfirmation:
    """The person's confirm of one Empty pendant run on one device and one link.

    Live from the confirm until the run ends (or is cancelled): ``StorageSync`` sends a
    delete only while it is live and names the address of the identity the sync is bound
    to. Only a route that has passed every check builds one; nothing else does.
    """

    def __init__(self, address: str, link: str) -> None:
        self.address = address
        self.link = link
        self._live = True

    @property
    def live(self) -> bool:
        return self._live

    def revoke(self) -> None:
        self._live = False


# -- events -------------------------------------------------------------------

@dataclass(frozen=True)
class Start:
    """The confirmation passed every check: begin with a read of the count."""


@dataclass(frozen=True)
class StatusRead:
    count: int


@dataclass(frozen=True)
class Reply:
    """A notification on the storage command characteristic during the run."""

    data: bytes


@dataclass(frozen=True)
class StatusReadFailed:
    detail: str        # for the log only


@dataclass(frozen=True)
class TimerFired:
    id: int


@dataclass(frozen=True)
class Cancel:
    """The person asked to stop: no new delete; a delete already out is waited for."""


@dataclass(frozen=True)
class LinkLost:
    """The link the run was confirmed on ended, or another device took its place."""


@dataclass(frozen=True)
class DeleteRefused:
    """The command boundary refused the delete (``StorageRefusedError``)."""

    detail: str


@dataclass(frozen=True)
class WriteFailed:
    detail: str


# -- actions ------------------------------------------------------------------

@dataclass(frozen=True)
class ReadStatus:
    pass


@dataclass(frozen=True)
class Delete:
    """Write DELETE index 0 (``StorageSync.delete_index_zero``)."""


@dataclass(frozen=True)
class StartTimer:
    id: int
    seconds: float


@dataclass(frozen=True)
class Log:
    level: int
    message: str


@dataclass(frozen=True)
class Ended:
    """The run ended: record it (the log, the events row, the app's status)."""

    status: EmptyStatus


# What the run waits for.
_NONE, _READING, _AWAITING_REPLY = "none", "reading", "awaiting_reply"
_SETTLING, _NOT_READY, _OUT_OF_RANGE = "settling", "not_ready", "out_of_range"


class EmptyRun:
    def __init__(self, *, route: str, address: str) -> None:
        self.route = route
        self.address = address
        self.status = EmptyStatus()
        self._step = _NONE
        self._awaited_timer: Optional[int] = None
        self._next_timer = 0
        self._started_logged = False
        self._not_ready_waited = 0.0          # this stretch of 9s, its waits added up
        self._not_ready_since: Optional[float] = None
        self._after_out_of_range = False      # the read that follows reply 8: no delete after it
        self._answered_since_count = False    # a delete answered 0 since the last count
        self._deletes_without_fall = 0
        self._cancel_requested = False
        self._progress_logged = 0

    def handle(self, event, *, now: float) -> list:
        """The actions ``event`` calls for. A run that has ended calls for none, ever."""
        if self.status.state == "ended":
            return []
        if isinstance(event, Start):
            if self.status.state != "idle":
                return []
            self.status = replace(self.status, state="running", started_at=now)
            return self._read_status()
        if isinstance(event, StatusRead):
            if self._step != _READING:
                return []
            self._awaited_timer = None
            return self._counted(int(event.count), now)
        if isinstance(event, StatusReadFailed):
            if self._step != _READING:
                return []
            return self._end("stopped", now, reason=STATUS_READ_FAILED, detail=event.detail)
        if isinstance(event, Reply):
            if self._step != _AWAITING_REPLY:
                return [self._log(f"reply {event.data.hex() or 'empty'} arrived with no delete "
                                  "out; ignored, not counted", logging.WARNING)]
            if len(event.data) != 1:
                return [self._log(f"a {len(event.data)}-byte notification is not a delete "
                                  "reply; ignored", logging.WARNING)]
            code = event.data[0]
            self.status = replace(self.status, reply=code)
            if code == p.STATUS_OK:
                self._not_ready_waited = 0.0
                self._answered_since_count = True
                self._step = _SETTLING
                return [self._timer(COUNT_SETTLE_S)]
            if code == p.STATUS_STORAGE_NOT_READY:
                if self._cancel_requested:
                    return self._end("cancelled", now)
                if self._not_ready_waited + NOT_READY_WAIT_S > NOT_READY_LIMIT_S:
                    return self._end("stopped", now, reason=NOT_READY_TOO_LONG)
                self._step, self._not_ready_since = _NOT_READY, now
                return [self._log(f"storage not ready (reply {code}); trying again in "
                                  f"{NOT_READY_WAIT_S:.0f} s"), self._timer(NOT_READY_WAIT_S)]
            if code == REPLY_INDEX_OUT_OF_RANGE:
                self._step = _OUT_OF_RANGE
                return [self._log(f"the pendant says there is no first recording (reply "
                                  f"{code}); reading the count again in "
                                  f"{OUT_OF_RANGE_WAIT_S:.0f} s"), self._timer(OUT_OF_RANGE_WAIT_S)]
            name = p.STATUS_NAMES.get(code, "not a known status")
            return [self._log(f"the pendant answered the delete with reply {code} ({name})",
                              logging.WARNING)] + self._end("stopped", now, reason=UNEXPECTED_REPLY)
        if isinstance(event, Cancel):
            if not self.status.active:
                return []
            if self._step != _AWAITING_REPLY:
                return self._end("cancelled", now)   # nothing is out: nothing to wait for
            if self._cancel_requested:
                return []
            self._cancel_requested = True
            self.status = replace(self.status, state="stopping")
            return [self._log("Cancel asked; stopping after the delete in flight")]
        if isinstance(event, LinkLost):
            if not self.status.active:
                return []
            return self._end("cancelled" if self._cancel_requested else "link_lost", now,
                             unanswered=self._step == _AWAITING_REPLY)
        if isinstance(event, (DeleteRefused, WriteFailed)):
            if self._step != _AWAITING_REPLY:
                return []
            refused = isinstance(event, DeleteRefused)
            # A write that failed may still have reached the pendant; a refused one was not sent.
            return self._end("stopped", now, reason=DELETE_REFUSED if refused else WRITE_FAILED,
                             unanswered=not refused, detail=event.detail)
        if isinstance(event, TimerFired):
            if event.id != self._awaited_timer:
                return []   # a timer of an earlier step is void
            self._awaited_timer = None
            if self._step == _READING:
                return self._end("stopped", now, reason=STATUS_TIMEOUT)
            if self._step == _AWAITING_REPLY:
                # A one-byte reply names no delete, so a late one must not be taken for
                # the next delete's: the run ends here.
                return self._end("stopped", now, reason=NO_REPLY, unanswered=True)
            if self._step == _SETTLING:
                return self._read_status()
            if self._step == _NOT_READY:
                # A timer that fires late has waited longer; a wait is never counted short.
                self._not_ready_waited += max(now - self._not_ready_since, NOT_READY_WAIT_S)
                return self._read_status()
            if self._step == _OUT_OF_RANGE:
                self._after_out_of_range = True
                return self._read_status()
        return []

    # -- steps ------------------------------------------------------------------

    def _counted(self, count: int, now: float) -> list:
        first = self.status.first_count if self.status.first_count is not None else count
        previous = self.status.remaining
        fell = previous is not None and count < previous
        if fell:
            self._not_ready_waited = 0.0
        if self._answered_since_count:
            self._answered_since_count = False
            self._deletes_without_fall = 0 if fell else self._deletes_without_fall + 1
        self.status = replace(self.status, first_count=first, remaining=count,
                              deleted=max(0, first - count))
        lines = []
        if not self._started_logged:
            self._started_logged = True
            lines.append(self._log(f"started ({self.route}, {self.address}); "
                                   f"the pendant counts {count} recordings"))
        elif self.status.deleted >= self._progress_logged + LOG_EVERY:
            self._progress_logged = self.status.deleted - self.status.deleted % LOG_EVERY
            lines.append(self._log(f"{self.status.deleted} deleted, {count} left "
                                   f"({self.route}, {self.address})"))
        if count == 0:
            return lines + self._end("emptied", now)
        if self._deletes_without_fall >= EMPTY_COUNT_NOT_FALLING_LIMIT:
            return lines + self._end("stopped", now, reason=COUNT_NOT_FALLING)
        if self._after_out_of_range:
            return lines + self._end("stopped", now, reason=OUT_OF_RANGE_WITH_FILES)
        if self._cancel_requested:
            return lines + self._end("cancelled", now)
        self._step = _AWAITING_REPLY
        return lines + [Delete(), self._timer(REPLY_DEADLINE_S)]

    def _read_status(self) -> list:
        self._step = _READING
        return [ReadStatus(), self._timer(STATUS_DEADLINE_S)]

    def _timer(self, seconds: float) -> StartTimer:
        self._next_timer += 1
        self._awaited_timer = self._next_timer
        return StartTimer(self._next_timer, seconds)

    def _end(self, outcome: str, now: float, *, reason: Optional[str] = None,
             unanswered: bool = False, detail: Optional[str] = None) -> list:
        self._step = _NONE
        self._awaited_timer = None
        self._cancel_requested = False
        self.status = replace(self.status, state="ended", outcome=outcome, reason=reason,
                              delete_unanswered=unanswered, ended_at=now)
        s = self.status
        left = "the count was not read" if s.remaining is None else f"{s.remaining} left"
        # A run that began has its start line, also when its first count never came.
        start = [] if self._started_logged else [self._log(
            f"started ({self.route}, {self.address}); the count was not read")]
        self._started_logged = True
        how = outcome + (f" {reason}" if reason else "") + (f" ({detail})" if detail else "")
        unanswered_note = "; the last delete was not answered" if unanswered else ""
        level = logging.INFO if outcome in ("emptied", "cancelled") else logging.WARNING
        return start + [self._log(f"ended ({self.route}, {self.address}): {how}; "
                                  f"{s.deleted} deleted, {left}; last reply {s.reply}"
                                  f"{unanswered_note}", level),
                        Ended(s)]

    @staticmethod
    def _log(message: str, level: int = logging.INFO) -> Log:
        return Log(level, "Empty pendant " + message)
