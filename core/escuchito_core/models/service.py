"""``models.list``, ``models.download`` (a long call run through ``jobs``) and ``models.cancel`` (MOD-4 to MOD-7; spec appendix B).

A service module of the service list (``services.py``, plan 6.2), filled by lane L06. It is
the thin handler and job layer over the two parts that do the work: ``downloader`` fetches
a catalogue file and holds the host policy (redirects, retries, resume, no proxy; NFR-5),
and ``installer`` owns every file a download writes in ``<home>/models/`` (the held folder,
the partial file, the sha256 check, extraction, publication and reclamation). ``_download``
is the one seam that runs them in order; ``store`` says what is installed.

A download starts only from ``models.download`` (MOD-5) and runs as a job off the read loop
(SAT-28). Cancel removes the partial file; an interruption keeps it for the next download.
"""
from __future__ import annotations

import threading

from . import downloader, installer, store
from .installer import ModelBusy, hold  # noqa: F401 (part of this module's interface)
from .store import ModelError

# What ``models.list`` shows of each catalogue entry, beside its status.
_LISTED = ("id", "kind", "name", "file", "size", "licence", "notice", "archive")


def handlers(ctx) -> dict:
    """Method name to handler, each taking the request's params. ``ctx`` is the
    ``services.ServiceContext``."""
    running: dict = {}  # model id to the id of the job downloading it
    installing: set = set()  # model ids whose job has begun to install: cancel is refused
    lock = threading.Lock()

    def list_models(_params):
        paths = ctx.paths()
        installer.reclaim(paths)
        return {"folder": str(paths.models_dir), "models": [
            {**{key: item[key] for key in _LISTED}, **store.status(item["id"], paths),
             "downloaded": store.downloaded(item["id"], paths), "job_id": running.get(item["id"])}
            for item in store.catalogue()["models"]]}

    def download(params):
        item = store.entry(_model_id(params))
        paths = ctx.paths()
        with lock:
            if item["id"] not in running:
                running[item["id"]] = ctx.jobs.submit("models.download", lambda job: run(job, item, paths))
            return {"job_id": running[item["id"]]}

    def run(job, item, paths):
        def begin_install() -> bool:
            """The job's one decision: False when it was cancelled; else, from here on, a
            cancel is refused, so the job's end agrees with what is installed."""
            with lock:
                if job.cancelled.is_set():
                    return False
                installing.add(item["id"])
                return True

        try:
            installer.reclaim(paths)
            return _download(job, item, paths, begin_install)
        finally:
            with lock:
                if running.get(item["id"]) == job.id:
                    del running[item["id"]]
                    installing.discard(item["id"])

    def cancel(params):
        """Cancel the model's download unless its install has begun. A cancelled job is
        dropped from ``running`` at once, so a Download straight after starts a new job."""
        model_id = _model_id(params)
        with lock:
            if model_id in installing:
                return {"cancelled": False}
            job_id = running.pop(model_id, None)
            return {"cancelled": job_id is not None and ctx.jobs.cancel(job_id)}

    return {"models.list": list_models, "models.download": download, "models.cancel": cancel}


def _model_id(params) -> str:
    if not isinstance(params, dict) or not isinstance(params.get("id"), str):
        raise ModelError("a model id is required")
    return params["id"]


def _download(job, item: dict, paths, begin_install) -> dict:
    """One download job, in order: the model's status (checked here, off the read loop),
    the held folder, the fetch into the partial file, the check and publication, and an
    archive's extraction. ``begin_install()`` is asked once, after the fetch and before
    anything is put in place: False (cancelled) ends the job, and the partial file goes with
    it; True and the job installs, a later cancel refused."""
    cancelled = {"id": item["id"], "cancelled": True}
    found = store.status(item["id"], paths)
    if found["installed"]:
        return found
    with installer.hold(item, paths) as here:
        final = here / item["file"]
        # An archive checked and put in place by a download that stopped before extracting
        # it is extracted now, not fetched again.
        if not (item["archive"] and final.exists()
                and store.failed_check(final, item["size"], item["sha256"], here, follow=False) is None):
            with installer.partial(job, item, paths) as stream:
                downloader.fetch(job, item, stream)
                go = begin_install()  # inside, so the partial is removed by the same decision
            if not go:
                return cancelled
            installer.install(item, here, store.partial_path(item, paths), final)
        elif not begin_install():
            return cancelled
        if item["archive"]:
            installer.extract(item, here, final)
        return store.status(item["id"], paths)
