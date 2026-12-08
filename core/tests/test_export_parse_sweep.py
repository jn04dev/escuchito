"""Differential sweep of ``export.write``'s request check, ``export_service.parse`` (UI-8).

The coordinator's rule that rule code gets a generative sweep (plan 5.2), for a validator:
generated requests run through ``parse``, and each answer is judged by the oracle below,
the rule as the module docstring states it. ``parse`` must return exactly the oracle's
``Request``, or refuse with ``ExportError`` where the oracle refuses; any other exception
fails (L13 deferred row 5: a list as ``format`` raised ``TypeError``).

Inputs: a valid request changed by every single (key, value) of the vocabulary, then by
chains of two and three changes (a change sets a key to a value, or removes it), and
requests that are not objects. A request arrives as JSON, so the vocabulary is what JSON
carries (an object's keys are always text): each parameter name, a near miss of each and
unknown names; values of every JSON type, each format word with every ``str.isspace()`` character,
``\\n``, ``\\r\\n`` and a lone ``\\r`` before or after it, and lists of ids with
duplicates, booleans, text and floats.

Seeds: the pinned ones plus one fresh seed every run; a failure names its seed and case,
and ``ESCUCHITO_EXPORT_SWEEP_SEED=<n>`` replays seed ``n`` as the fresh one.

The base: set ``ESCUCHITO_EXPORT_PARSE_BASE`` to another ``export_service.py`` (``main``'s,
or the last gated head's) to run it beside the head; the test then fails when the head
gets wrong any input the base gets right. Without it, the head is judged by the oracle
alone, which is stricter: no wrong answer at all.
"""
import importlib.util
import itertools
import os
import random
import secrets
import sys
import unittest

from escuchito_core import export_service
from escuchito_core.export_service import ExportError, Request

PINNED_SEEDS = (0, 1, 31, 601823, 20261123)
CHAINS_PER_SEED = 300
FIELDS = ("ids", "format", "names", "timestamps")
KEYS = FIELDS + ("IDS", "format ", "Names", "folder", "", "1", "null")
SPACES = sorted({chr(c) for c in range(0x110000) if chr(c).isspace()} | {"\r\n"})
WORDS = ("markdown", "text")
VALUES = ([1], [1, 2], [3, 1, 2], [], [1, 1], [True], [False, 1], ["1"], [1.0], [[1]], [None], [-1], [0],
          1, 0, -1, 1.5, float("nan"), True, False, None, "", "pdf", "Markdown", "TEXT", "md", ".md",
          ["markdown"], ["markdown", "text"], {"markdown": 1}, "yes", "true", {"ids": [1]}, [[]],
          *WORDS, *(w + s for w in WORDS for s in SPACES), *(s + w for w in WORDS for s in SPACES[:6]))
VALID = {"ids": [1], "format": "markdown"}


def oracle(params):
    """The rule: an object with no other names; ``ids`` a list of whole numbers (not true
    or false), at least one, each once; ``format`` the text ``markdown`` or ``text``;
    ``names`` and ``timestamps`` true or false when given (default true). The ``Request``,
    or None when refused."""
    if not isinstance(params, dict) or any(key not in FIELDS for key in params):
        return None
    ids = params.get("ids")
    if not isinstance(ids, list) or not ids or any(type(i) is not int for i in ids) or len(set(ids)) != len(ids):
        return None
    fmt = params.get("format")
    if type(fmt) is not str or fmt not in WORDS:
        return None
    flags = [params.get(flag, True) for flag in ("names", "timestamps")]
    if any(type(flag) is not bool for flag in flags):
        return None
    return Request(tuple(ids), fmt, *flags)


def _changed(changes):
    params = dict(VALID)
    for key, value in changes:
        if value is _REMOVE:
            params.pop(key, None)
        else:
            params[key] = value
    return params


_REMOVE = object()
_STEPS = [(key, value) for key in KEYS for value in (*VALUES, _REMOVE)]
# Changes that keep a request valid, so chains reach acceptance as often as refusal.
_KEEPS = [("ids", [1, 2]), ("ids", [7]), ("format", "text"), ("format", "markdown"), ("names", False),
          ("names", True), ("timestamps", False), ("timestamps", _REMOVE), ("names", _REMOVE)]


def cases(seed):
    """``(label, params)``: every single change, ``CHAINS_PER_SEED`` chains of two and of
    three changes drawn with ``seed``, and requests that are not objects."""
    rng = random.Random(seed)
    for step in _STEPS:
        yield f"seed {seed} change {step[0]!r}={step[1]!r}", _changed([step])
    for size in (2, 3):
        for _ in range(CHAINS_PER_SEED):
            chain = [rng.choice(_STEPS if rng.random() < 0.4 else _KEEPS) for _ in range(size)]
            yield f"seed {seed} chain {[(k, v) for k, v in chain]!r}", _changed(chain)
    for value in (None, [VALID], "ids", 1, 1.5, True, [["ids", [1]]], VALID["ids"]):
        yield f"seed {seed} not an object {value!r}", value


def answer(parse, params):
    """What ``parse`` gave: the ``Request``, ``"refused"`` (``ExportError``), or the
    name of any other exception it raised."""
    try:
        return parse(params)
    except ExportError:
        return "refused"
    except Exception as exc:  # noqa: BLE001 - any other exception is a wrong answer
        return f"raised {type(exc).__name__}: {exc}"


def right(got, params) -> bool:
    expected = oracle(params)
    return got == "refused" if expected is None else got == expected


def _base_parse():
    path = os.environ.get("ESCUCHITO_EXPORT_PARSE_BASE")
    if not path:
        return None
    spec = importlib.util.spec_from_file_location("escuchito_core._export_parse_base", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    error = module.ExportError

    def parse(params):
        try:
            return module.parse(params)
        except error as exc:
            raise ExportError(str(exc)) from exc
    return parse


class ParseSweepTests(unittest.TestCase):
    def test_the_head_answers_every_generated_request_as_the_rule_says(self):
        fresh = int(os.environ.get("ESCUCHITO_EXPORT_SWEEP_SEED") or secrets.randbelow(2**32))
        base = _base_parse()
        wrong, base_wrong, total = [], 0, 0
        for seed in (*PINNED_SEEDS, fresh):
            for label, params in cases(seed):
                total += 1
                got = answer(export_service.parse, params)
                if base is not None:
                    base_wrong += not right(answer(base, params), params)
                if not right(got, params):   # wrong is worse than the base whatever the base did
                    wrong.append(f"{label}: got {got!r}, the rule says {oracle(params) or 'refused'!r}")
        if base is not None:
            print(f"export parse sweep: {total} requests, base wrong on {base_wrong}, head wrong on "
                  f"{len(wrong)} (fresh seed {fresh})", file=sys.stderr)
        self.assertEqual(wrong[:20], [], f"{len(wrong)} of {total} wrong; fresh seed {fresh}")

    def test_the_generator_reaches_both_answers_and_every_key(self):
        seen = [(params, oracle(params)) for _label, params in cases(0)]
        self.assertGreater(sum(r is not None for _p, r in seen), 50)
        self.assertGreater(sum(r is None for _p, r in seen), 50)
        keys = set(itertools.chain.from_iterable(p for p, _r in seen if isinstance(p, dict)))
        self.assertEqual(keys, set(KEYS))


if __name__ == "__main__":
    unittest.main()
