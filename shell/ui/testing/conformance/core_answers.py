"""The real core's half of the fake core's conformance cases (cases.json beside this file).

Each synthetic request goes through the core's own handler: ``export.write`` through
``export_service``, ``people.*`` through ``people_service`` on a scratch version 6 store,
``settings.set``, ``command`` and ``transcripts.batch`` through ``AppService``'s own, with the app's state given by the case (its processes are not
started), and each day placement through ``library.days.place``.
Each capture transition runs in ``core_transitions.py``.
What is kept of each answer is what the fake must agree on: accepted or refused, the reply's
field names (and those of the first item of a list of objects), and the kinds of the jobs it
started. A refusal keeps its kind (``ExportError``), for the reader; the fake's is not
compared. The field names of the core's ``settings.get`` reply are kept once, as
``settings_fields``, and an answer with those same fields says ``"fields": "settings"``; so
are a ``library.recording`` reply's, as ``recording_fields`` and ``"fields": "recording"``.
The field names of ``status``'s ``device`` are kept once too, as ``status_device_fields``, and
the JSON types of the guard's three ``device`` fields and of ``summary.reason``, unmeasured and
measured, as ``field_types`` (``core_field_types.py``).
Each sequence of ``sequences.json``, ``speaker-sequences.json`` and ``people-sequences.json`` runs its steps, in order, on one fresh app: the
``speakers.*``, ``people.*``, ``library.*``, storage, ``models.*`` and ``transcripts.batch`` handlers over a scratch store holding
the fake's people and the recordings the sequences use (its ``store``, built by
``core_store.py``), and a scratch Hugging Face cache (``HF_HUB_CACHE``, which
``storage_service.cache_root`` reads) holding the core's two obsolete entries, one a folder
and one a link. A step keeps accepted or refused, the reply's field names, and the values its
``keep`` names (``pick``); a step of the reader, the list or the search (``TREED``) also keeps
its reply's whole key tree (``tree``), named, each distinct tree once, in tree-answers.json. A
param ``{"$from": [step, path]}`` is that earlier step's reply value. Every job's work is held
(``Jobs``); a step ``{"job": id}`` runs it and keeps the state it ends in. The sequences' answers
are kept beside their tables, in sequence-answers.json (with ``recording_fields``),
speaker-answers.json and people-answers.json; the rest in core-answers.json.
conformance.test.mjs runs the same tables through the fake core and compares.

Run it from ``core/`` with the core's Python, writing no bytecode:

    python -B ../shell/ui/testing/conformance/core_answers.py          # print the five files' text
    python -B ../shell/ui/testing/conformance/core_answers.py --write  # update the five files

It writes nothing else: the scratch homes go under the system's temporary folder (TMPDIR)
and are removed.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(HERE.parents[3] / "core"))

from escuchito_core import export_service, services, storage_service, summary_service  # noqa: E402
from escuchito_core import worker_restart_service  # noqa: E402
from escuchito_core.app_service import AppService  # noqa: E402
from escuchito_core.config import Paths  # noqa: E402
from escuchito_core.db import open_db  # noqa: E402
from escuchito_core.jobs import Job  # noqa: E402
from escuchito_core.library import days, service as library_service  # noqa: E402
from escuchito_core.models import service as model_service  # noqa: E402
from escuchito_core.settings import Settings  # noqa: E402
from escuchito_core.speakers import people_service, service as speakers_service  # noqa: E402
from core_store import NOW, obsolete_cache, recordings  # noqa: E402
from core_field_types import field_values  # noqa: E402
from core_transitions import status_device_fields, transition  # noqa: E402

# Each sequence table and the file that keeps its answers; the first holds the store.
TABLES = (("sequences.json", "sequence-answers.json"), ("speaker-sequences.json", "speaker-answers.json"),
          ("people-sequences.json", "people-answers.json"))


class Jobs:
    """``jobs.JobRunner``'s ``submit`` and ``cancel``: keeps each kind and holds each job's
    work, which runs only when a sequence's ``job`` step asks (``run``)."""

    def __init__(self):
        self.kinds = []
        self.held = {}

    def submit(self, kind, fn):
        self.kinds.append(kind)
        self.held[len(self.kinds)] = (Job(len(self.kinds), kind, lambda *a, **k: True), fn)
        return len(self.kinds)

    def cancel(self, job_id) -> bool:
        if job_id not in self.held:
            return False
        self.held[job_id][0].cancelled.set()
        return True

    def run(self, job_id) -> str:
        """The held job's work, to its end, and the state its ``job_progress`` ends in, as
        ``JobRunner._run`` decides it. A job not cancelled is refused: a model's would
        download it."""
        job, fn = self.held.pop(job_id)
        if not threading.Event.is_set(job.cancelled):   # not marked as seen by the job
            raise SystemExit(f"job {job_id} ({job.kind}) is not cancelled: it is not run here")
        try:
            fn(job)
            state = "done"
        except Exception:  # noqa: BLE001 - a job's failure is its end state
            state = "failed"
        return "cancelled" if job.cancelled.seen else state


def context(root: Path, settings: Settings, jobs: Jobs) -> services.ServiceContext:
    paths = Paths(home=root / "home", transcripts_dir=root / "out")
    paths.ensure_dirs()
    return services.ServiceContext(
        conn=lambda: open_db(paths.store), paths=lambda: paths, settings=lambda: settings,
        jobs=jobs, push=lambda *a: None, blocked_reason=lambda: None, stop=threading.Event())


def one_person(ctx) -> None:
    """One person with one saved voice, so a listing has an item and a delete has a count."""
    conn = ctx.conn()
    try:
        with conn:
            person = conn.execute("INSERT INTO people(name, name_key, created_at, updated_at) VALUES "
                                  "('Persona Prueba', 'persona prueba', ?, ?)", (NOW, NOW)).lastrowid
            conn.execute("INSERT INTO voiceprints(person_id, model, vector, created_at) VALUES (?, 'fake', ?, ?)",
                         (person, b"\0" * 16, NOW))
    finally:
        conn.close()


def app_service(root: Path, settings: Settings, state: str) -> AppService:
    """The app's settings handler over a scratch home, in the case's state, its processes
    left alone (they are not started here)."""
    app = AppService.__new__(AppService)
    app._settings_lock, app._review_lock = threading.Lock(), threading.RLock()   # as __init__ makes them
    app._client_mode = False
    app.settings = settings
    app.paths = Paths(home=root / "home", transcripts_dir=root / "out")
    app.paths.ensure_dirs()
    app._snapshot = lambda: {"state": state}
    for name in ("_shutdown_children", "_restart_children", "_start_children"):
        setattr(app, name, lambda *a, **k: None)
    return app


def settings_fields(base: dict) -> list:
    """The field names of the core's ``settings.get`` reply (``AppService._settings_get``)."""
    with tempfile.TemporaryDirectory(prefix="l16-conformance-") as tmp:
        return sorted(app_service(Path(tmp), Settings(**base), "idle")._settings_get(None))


def shape(result) -> dict:
    answer = {"ok": True, "fields": sorted(result) if isinstance(result, dict) else None}
    items = {key: sorted(value[0]) for key, value in (result or {}).items()
             if isinstance(value, list) and value and isinstance(value[0], dict)}
    if items:
        answer["items"] = items
    return answer


def answer(case: dict, base: dict) -> dict:
    settings = Settings(**base)
    jobs = Jobs()
    with tempfile.TemporaryDirectory(prefix="l16-conformance-") as tmp:
        root = Path(tmp)
        method, params = case["method"], case["params"]
        try:
            if method == "export.write":
                result = export_service.handlers(context(root, settings, jobs))[method](params)
            elif method.startswith("people."):
                ctx = context(root, settings, jobs)
                one_person(ctx)
                result = people_service.handlers(ctx)[method](params)
            elif method == "settings.set":
                result = app_service(root, settings, case["state"])._settings_set(params)
            elif method in ("command", "transcripts.batch"):
                app = app_service(root, settings, case["state"])
                result = (app._command if method == "command" else app._review_batch)(params)
            else:
                raise SystemExit(f"no core handler for {method}")
        except SystemExit:
            raise
        except Exception as exc:  # noqa: BLE001 - a refusal, as the server would answer it
            return {"ok": False, "error": type(exc).__name__}
    return {**shape(result), **({"jobs": jobs.kinds} if jobs.kinds else {})}


# The replies whose whole key tree a step keeps: the reader's, the list's and the search's.
TREED = ("library.recording", "library.days", "library.search")


def tree(value):
    """A reply's key tree: each value's JSON type, an object's keys with theirs, and a list's
    items merged into one tree per kind of item (``items``)."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return {type(None): "null", bool: "boolean", int: "number", float: "number", str: "string"}[type(value)]
    if isinstance(value, list):
        return items([tree(item) if not isinstance(item, dict) else
                      {**tree(item), **{k: f"={item[k]}" for k in kind_key(item)}} for item in value])
    return {key: tree(value[key]) for key in sorted(value)}


def kind_key(item: dict) -> list:
    """The key that tells a list's items apart (a row's ``type``, a search part's ``kind``)."""
    return next(([k] for k in ("type", "kind") if isinstance(item.get(k), str)), [])


def items(trees: list) -> list:
    """Item trees merged, one per kind (``"=line"``), in the order of the kinds."""
    out: dict = {}
    for t in trees:
        kind = next((t[k] for k in ("type", "kind") if isinstance(t, dict) and str(t.get(k, "")).startswith("=")), "")
        out[kind] = merge(out[kind], t) if kind in out else t
    return [out[kind] for kind in sorted(out)]


def merge(a, b):
    """Two trees of one kind of item: a null or an empty list says nothing; objects take every
    key either has; types that differ are both kept (``"number|string"``)."""
    if a == b or b == "null" or b == []:
        return a
    if a == "null" or a == []:
        return b
    if isinstance(a, dict) and isinstance(b, dict):
        return {k: merge(a[k], b[k]) if k in a and k in b else a.get(k, b.get(k)) for k in sorted({*a, *b})}
    if isinstance(a, list) and isinstance(b, list):
        return items(a + b)
    return "|".join(sorted({*str(a).split("|"), *str(b).split("|")}))


def found(value, parts: list) -> list:
    """Every value at ``parts`` under ``value``: ``key``, ``key[]`` (each item of a list) or
    ``*[]`` (each item of every list an object holds, in its order)."""
    if not parts:
        return [value]
    head, rest = parts[0], parts[1:]
    if head == "*[]":
        lists = [v for v in value.values() if isinstance(v, list)] if isinstance(value, dict) else []
        return [x for items in lists for item in items for x in found(item, rest)]
    key = head[:-2] if head.endswith("[]") else head
    value = value.get(key) if isinstance(value, dict) else None
    if not head.endswith("[]"):
        return found(value, rest)
    return [x for item in value for x in found(item, rest)] if isinstance(value, list) else [value]


def pick(result, path: str):
    """A reply value a step keeps: ``key``, or the list of values a path through lists finds
    (``key[].field``, ``days[].parts.*[].id``)."""
    values = found(result, path.split("."))
    return values if "[]" in path else values[0]


def resolve(params, results: list):
    if isinstance(params, dict):
        if set(params) == {"$from"}:
            step, path = params["$from"]
            return pick(results[step], path)
        return {key: resolve(value, results) for key, value in params.items()}
    return params


def sequence(case: dict, base: dict, store: dict) -> dict:
    """The case's steps on one fresh app (a new process: no Undo, no listing asked for)."""
    with tempfile.TemporaryDirectory(prefix="l16-conformance-") as tmp:
        root = Path(tmp)
        held = Jobs()
        ctx = context(root, Settings(**{**base, **case.get("settings", {})}), held)
        recordings(ctx, store)
        # The app's restart guard, as ``bind`` gives it: no worker starts here, one runs.
        worker_restart_service.bind(ctx, SimpleNamespace(restart=lambda: {"started": False}))
        handlers = {**worker_restart_service.handlers(ctx), **speakers_service.handlers(ctx), **people_service.handlers(ctx), **library_service.handlers(ctx),
                    **storage_service.handlers(ctx), **summary_service.handlers(ctx), **model_service.handlers(ctx),
                    "transcripts.batch": app_service(root, ctx.settings(), "idle")._review_batch}
        storage_service._SHOWN = storage_service._Shown()
        was = os.environ.get("HF_HUB_CACHE")
        os.environ["HF_HUB_CACHE"] = str(obsolete_cache(root))
        results, steps = [], []
        try:
            for step in case["steps"]:
                if "job" in step:
                    steps.append({"ok": True, "ended": held.run(resolve(step["job"], results))})
                    results.append(None)
                    continue
                if step["method"] not in handlers:
                    raise SystemExit(f"no core handler for {step['method']}")
                try:
                    result = handlers[step["method"]](resolve(step["params"], results))
                except Exception as exc:  # noqa: BLE001 - a refusal, as the server would answer it
                    results.append(None)
                    steps.append({"ok": False, "error": type(exc).__name__})
                    continue
                results.append(result)
                kept = {path: pick(result, path) for path in step.get("keep", [])}
                steps.append({"ok": True, "fields": shape(result)["fields"], **({"values": kept} if kept else {}),
                              **({"tree": tree(result)} if step["method"] in TREED else {})})
        finally:
            if was is None:
                os.environ.pop("HF_HUB_CACHE", None)
            else:
                os.environ["HF_HUB_CACHE"] = was
    return {"name": case["name"], "steps": steps}


def one_per_line(doc: dict) -> str:
    """JSON with each item of a top-level list on its own line: small, and a diff names the case."""
    parts = []
    for key, value in doc.items():
        body = (",\n".join(f"  {json.dumps(item, ensure_ascii=False)}" for item in value) if isinstance(value, list)
                else None)
        parts.append(f" {json.dumps(key)}: [\n{body}\n ]" if body is not None else f" {json.dumps(key)}: {json.dumps(value, ensure_ascii=False)}")
    return "{\n" + ",\n".join(parts) + "\n}\n"


def main(argv) -> int:
    cases = json.loads((HERE / "cases.json").read_text(encoding="utf-8"))
    tables = [(json.loads((HERE / name).read_text(encoding="utf-8")), answers) for name, answers in TABLES]
    store = tables[0][0]["store"]
    base = cases["settings"]
    fields = settings_fields(base)
    calls = [{"name": case["name"], **answer(case, base)} for case in cases["calls"]]
    runs = [(table["sequences"], [sequence(case, base, store) for case in table["sequences"]], answers)
            for table, answers in tables]
    recording = next((step["fields"] for asked_cases, ones, _ in runs for case, one in zip(asked_cases, ones)
                      for asked, step in zip(case["steps"], one["steps"])
                      if asked.get("method") == "library.recording" and step["ok"]), None)
    out = {
        "settings_fields": fields,
        "status_device_fields": status_device_fields(base),
        "field_types": {state: {key: tree(value) for key, value in fields.items()} for state, fields in field_values(base).items()},
        "calls": [{**one, "fields": "settings"} if one.get("fields") == fields else one for one in calls],
        "places": [{**p, **{"day": (at := days.place(p["stamp"], p["day_parts"])).day.isoformat(),
                             "part": at.part, "clock": at.clock}} for p in cases["places"]],
        "transitions": [transition(case, base) for case in cases["transitions"]],
    }
    texts = {"core-answers.json": one_per_line(out)}
    trees: list = []   # each distinct tree once, named by its method and number

    def named(method: str, step: dict) -> dict:
        if "tree" not in step:
            return step
        same = [one for one in trees if one["name"].startswith(method + " ")]
        name = next((one["name"] for one in same if one["tree"] == step["tree"]), f"{method} {len(same) + 1}")
        if name not in [one["name"] for one in trees]:
            trees.append({"name": name, "tree": step["tree"]})
        return {**step, "tree": name}
    for at, (asked_cases, ones, answers) in enumerate(runs):
        kept = [{**one, "steps": [named(asked.get("method"), {**step, "fields": "recording"} if step.get("fields") == recording else step)
                                  for asked, step in zip(case["steps"], one["steps"])]} for case, one in zip(asked_cases, ones)]
        texts[answers] = one_per_line({**({"recording_fields": recording} if at == 0 else {}), "sequences": kept})
    texts["tree-answers.json"] = one_per_line({"trees": trees})
    if "--write" in argv:
        for name, text in texts.items():
            (HERE / name).write_text(text, encoding="utf-8")
    else:
        sys.stdout.write("".join(texts.values()))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
