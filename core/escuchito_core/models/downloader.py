"""Fetching one catalogue file over the network, and the host policy that bounds it (MOD-4, NFR-5).

Filled by lane L06 as one of the three parts of ``models.service`` (plan 6.2): it fills an
open partial file from the entry's URL and knows nothing of where the file goes. It:

* resumes the partial file from its end with a ``Range`` request, and again within the job
  after a dropped connection (``RETRY_PAUSES``); after that the job fails and the partial
  file stays for the next download (MOD-4, SAT-7);
* reaches only the entry's host and the delivery hosts the catalogue lists, over https
  (plain http to loopback only): a redirect anywhere else is refused before it is looked up,
  and no proxy is used, system or environment (NFR-5);
* stops a body longer than the catalogue's size.
"""
from __future__ import annotations

import http.client
import os
import re
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from .. import tls
from . import store
from .store import ModelError

# Bytes read per network read, and the least time between two progress pushes.
CHUNK = 1 << 16
PROGRESS_EVERY = 0.25
# Seconds a connection may stay silent before the attempt fails.
TIMEOUT = 30
# Seconds to wait before each new attempt after a dropped connection; one attempt more than
# this list, and the job fails with the partial file kept for the next download.
RETRY_PAUSES = (1, 2, 4)


class _Retry(Exception):
    """An attempt that may be made again from where it stopped: the connection dropped or
    closed early, or the server was busy."""


def fetch(job, item: dict, stream) -> None:
    """Fill ``stream`` (the partial file, open for reading and writing) to the catalogue's
    size, resuming from its end (MOD-4). A dropped connection is tried again from where it
    stopped; after ``RETRY_PAUSES`` attempts without progress ``ModelError`` says so and the
    partial file stays, so the next download resumes it. Returns early on ``job.cancelled``."""
    report = _Progress(job, item)
    failures = 0
    while not job.cancelled.is_set():
        have = stream.seek(0, os.SEEK_END)
        if have > item["size"]:
            have = _restart(stream)
        if have == item["size"]:
            report(have, force=True)
            return
        try:
            _attempt(job, item, stream, have, report)
        except _Retry as exc:
            if stream.seek(0, os.SEEK_END) > have:
                failures = 0
                continue
            if failures == len(RETRY_PAUSES):
                raise ModelError(f"the download of {item['id']} stopped ({exc}); download it "
                                 f"again to resume") from exc
            job.cancelled.wait(RETRY_PAUSES[failures])
            failures += 1


def _restart(stream) -> int:
    stream.seek(0)
    stream.truncate()
    return 0


def _attempt(job, item: dict, stream, have: int, report) -> None:
    request = urllib.request.Request(item["url"], headers={"Accept-Encoding": "identity"})
    if have:
        request.add_header("Range", f"bytes={have}-")
    try:
        answer = opener(item).open(request, timeout=TIMEOUT)
    except urllib.error.HTTPError as exc:
        exc.close()
        if exc.code >= 500 or exc.code in (408, 429):
            raise _Retry(f"the server answered {exc.code}") from exc
        if exc.code == 416:  # the partial file does not fit the server's: start again
            _restart(stream)
            raise _Retry("the server refused the range asked for") from exc
        raise ModelError(f"the download of {item['id']} was refused: the server answered "
                         f"{exc.code}") from exc
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        raise _Retry(str(getattr(exc, "reason", exc))) from exc
    with answer:
        if answer.status == 200 or not have:
            have = _restart(stream)
        elif answer.status != 206 or _range_start(answer, item["size"]) != have:
            _restart(stream)
            raise _Retry("the server answered another range than the one asked for")
        try:
            while block := answer.read(CHUNK):
                if job.cancelled.is_set():
                    return
                if stream.tell() + len(block) > item["size"]:
                    _restart(stream)
                    raise ModelError(f"the download of {item['id']} was longer than the "
                                     f"catalogue's size, so it was stopped and removed")
                stream.write(block)
                report(stream.tell())
        except (OSError, http.client.HTTPException) as exc:
            raise _Retry(f"the connection dropped: {exc}") from exc
    if stream.tell() < item["size"]:
        raise _Retry("the connection closed before the end of the file")


def opener(item: dict) -> urllib.request.OpenerDirector:
    """The opener of one download of ``item``: redirects only to the catalogue's hosts, and
    no proxy (an empty ``ProxyHandler`` replaces the one that reads the system's and the
    environment's settings), so the only connection made is to those hosts (NFR-5, M7).
    Its https connections trust ``tls.default_ssl_context()``; when no trusted authority is
    found the download fails at once, since trying again would not help."""
    try:
        context = tls.default_ssl_context()
    except tls.NoTrustedCertificates as exc:
        raise ModelError(f"the download of {item['id']} could not start: {exc}") from exc
    return urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                       urllib.request.HTTPSHandler(context=context),
                                       _CatalogueHosts(item))


class _CatalogueHosts(urllib.request.HTTPRedirectHandler):
    """Follows a redirect only to the entry's host or one of its delivery hosts, over https
    (plain http to loopback only), and refuses any other before it is looked up or
    contacted (NFR-5). A refusal is final: it is not tried again."""

    def __init__(self, item: dict) -> None:
        self.item = item
        self.hosts = {item["host"].lower(), *(h.lower() for h in item["delivery_hosts"])}

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        host = (target.hostname or "").lower()
        if host not in self.hosts:
            raise ModelError(f"the download was sent on to {host or newurl}, which the catalogue "
                             f"does not list for {self.item['id']}; nothing was fetched from it")
        if target.scheme != "https" and not (target.scheme == "http" and host in store.LOOPBACK):
            raise ModelError(f"the download was sent on to {host} over plain http, which is "
                             f"refused; nothing was fetched from it")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_CONTENT_RANGE = re.compile(r"bytes (\d+)-(\d+)/(\d+)")


def _range_start(answer, size: int) -> int:
    """Where a 206 answer starts, or -1 when it is not a range of the catalogue's file."""
    found = _CONTENT_RANGE.fullmatch(answer.headers.get("Content-Range", "").strip())
    if not found or int(found.group(3)) != size or int(found.group(2)) != size - 1:
        return -1
    return int(found.group(1))


class _Progress:
    """``job.progress`` at most every ``PROGRESS_EVERY`` seconds, and on ``force``."""

    def __init__(self, job, item: dict) -> None:
        self.job, self.item, self.last = job, item, 0.0

    def __call__(self, done: int, *, force: bool = False) -> None:
        now = time.monotonic()
        if force or now - self.last >= PROGRESS_EVERY:
            self.last = now
            self.job.progress(model=self.item["id"], done=done, total=self.item["size"])
