"""The ``people.*`` methods: ``list``, ``rename``, ``delete``, ``delete_voiceprints`` (SPK-8, SPK-16; spec appendix B).

A service module of the service list (``services.py``, plan 6.2), filled by lane L12.
Every call is short. A refused request raises ``people.Refused`` (a ``ValueError``).

| Method | Params | Answer |
|---|---|---|
| ``list`` | | ``people`` (each ``id``, ``name``, ``recordings``, ``voiceprints``), by name; ``saved_voices``: every voice saved, those with no name too (``voiceprints.saved_count``) |
| ``rename`` | ``person_id``, ``name`` | ``person_id`` |
| ``delete`` | ``person_id`` | ``person_id``, ``speakers`` (numbered again), ``voiceprints`` (deleted) |
| ``delete_voiceprints`` | ``confirm: true`` ("Delete all saved voices", after the user's confirm) | ``voiceprints`` (deleted: the ``saved_voices`` there were) |

``delete`` and ``delete_voiceprints`` remove voiceprints for good, so each first ends every
speaker Undo, of this app or another (``edits.Editor.ending``): it could otherwise name a
deleted person or bring a deleted voiceprint back. ``delete_voiceprints`` ends them inside
the transaction that deletes, so no other app's edit can begin one in between (ruling
ADV5-R); ``delete`` ends them just before it, and an Undo begun between the two that names
the deleted person or holds one of their voiceprints refuses once they are gone (person ids
are never reused). A voiceprint is never sent to the front end.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime

from ..library import change_mark
from . import constants, edits, people, profile, voiceprints
from .people import Refused


def _params(params) -> dict:
    if params is None:
        return {}
    if not isinstance(params, dict):
        raise Refused("params must be an object")
    return params


def handlers(ctx) -> dict:
    """Method name to handler, each taking the request's params. ``ctx`` is the
    ``services.ServiceContext``."""
    editor = edits.editor_for(ctx)

    def listing(params):
        with closing(ctx.conn()) as conn:
            # With the switch off no two voices are compared (SPK-9), so no profile is built.
            on = bool(getattr(ctx.settings(), "suggest_names", False))
            return {"people": people.listing(conn, profile.load(conn, constants.VOICEPRINT_MODEL_ID) if on else None),
                    "saved_voices": voiceprints.saved_count(conn)}

    def rename(params):
        p = _params(params)
        with closing(ctx.conn()) as conn:
            return people.rename(conn, p.get("person_id"), p.get("name"),
                                 now=datetime.now().astimezone().isoformat())

    def delete(params):
        p = _params(params)
        with closing(ctx.conn()) as conn:
            editor.forget(conn)   # its Undo could name the person or restore their voiceprint
            return people.delete(conn, p.get("person_id"))

    def delete_voiceprints(params):
        if _params(params).get("confirm") is not True:
            raise Refused('"Delete all saved voices" needs {"confirm": true}')
        with closing(ctx.conn()) as conn:
            with editor.ending(conn):   # an Undo could restore a voiceprint
                gone = voiceprints.delete_all(conn)
                change_mark.bump(conn)
        return {"voiceprints": gone}

    return {"people.list": listing, "people.rename": rename, "people.delete": delete,
            "people.delete_voiceprints": delete_voiceprints}
