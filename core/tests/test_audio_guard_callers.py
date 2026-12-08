"""Every caller of the kept-audio guards that decide what may be deleted is one judged
here (lane L31, fix round 1, A1-R): a new caller fails this test until it is judged and
added to ``JUDGED``.

The guards are ``audio_store.guards``' ``remove_source`` (the one unlink of a source),
``_sharers``, ``held``, ``in_trash``, ``trashed``, ``deleted`` and ``not_deleted``, and the
two wrappers that lead to the unlink, ``convert._remove_source`` and
``expire._source_done``. A reference counts wherever it is made: through the module under
any name, or a name imported from it.
"""
import ast
import unittest
from pathlib import Path

import escuchito_core

CORE = Path(escuchito_core.__file__).parent
GUARDS = {"remove_source", "_sharers", "held", "in_trash", "trashed", "deleted", "not_deleted"}
WRAPPERS = {"audio_store/convert.py": {"_remove_source"}, "audio_store/expire.py": {"_source_done"}}

# (module, the function making the reference, what it references): why it is safe.
JUDGED = {
    ("audio_store/guards.py", "deleted", "in_trash"): "passes over a recording planned for the Trash or in it: deletes nothing",
    ("audio_store/guards.py", "remove_source", "_sharers"): "the source's other segments, read before the unlink",
    ("audio_store/guards.py", "remove_source", "in_trash"): "a sharer's Trash move not finished holds the source (REFUSED)",
    ("audio_store/guards.py", "remove_source", "trashed"): "the same hold ends once the move has completed",
    ("audio_store/guards.py", "held", "_sharers"): "a pending command's hold, for the keep step's pick: deletes nothing",
    ("audio_store/convert.py", "startup_cleanup", "_remove_source"): "a kept segment's source, through remove_source",
    ("audio_store/convert.py", "startup_cleanup.free", "deleted"): "adopts and removes nothing for a recording in Deleted or the Trash",
    ("audio_store/convert.py", "_unkept", "not_deleted"): "the keep step's query leaves Deleted and Trash recordings out",
    ("audio_store/convert.py", "_next", "deleted"): "the keep step picks no recording in Deleted or the Trash",
    ("audio_store/convert.py", "_next", "held"): "the keep step picks no segment whose source a command holds",
    ("audio_store/convert.py", "_keep", "_remove_source"): "after the checked copy is recorded, through remove_source",
    ("audio_store/convert.py", "_remove_source", "remove_source"): "the keep step's and start-up clean-up's one unlink",
    ("audio_store/convert.py", "_record_kept", "in_trash"): "records nothing for a planned recording, and leaves its new copy (ADV-F1)",
    ("audio_store/expire.py", "expire", "in_trash"): "expiry passes over a recording the Trash owns",
    ("audio_store/expire.py", "_expire_row", "_source_done"): "a failed segment's source, or an expired row's, through remove_source",
    ("audio_store/expire.py", "_source_done", "remove_source"): "expiry's one unlink of a source",
}


def _references(relative: str, tree: ast.Module) -> set:
    """(module, enclosing function, guard) for each reference to a guard in ``tree``."""
    modules = set()   # the names the guards module is bound to in this file
    names = {}        # a name bound in this file to a guard: the guard it is
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == "guards":
                    modules.add(alias.asname or alias.name)
                elif (node.module or "").endswith("guards") and alias.name in GUARDS:
                    names[alias.asname or alias.name] = alias.name
        elif isinstance(node, ast.Import):
            modules.update(alias.asname for alias in node.names if alias.name.endswith(".guards") and alias.asname)
    if relative == "audio_store/guards.py":
        names.update({name: name for name in GUARDS})
    names.update({name: name for name in WRAPPERS.get(relative, ())})
    found = set()

    def through_module(node) -> bool:   # guards.<name>, an alias of it, or a.b.guards.<name>
        base = node.value
        return (isinstance(base, ast.Name) and base.id in modules) or \
            (isinstance(base, ast.Attribute) and base.attr == "guards")

    def visit(node, where):
        for child in ast.iter_child_nodes(node):
            inner = where
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                inner = f"{where}.{child.name}" if where else child.name
            if isinstance(child, ast.Attribute) and child.attr in GUARDS and through_module(child):
                found.add((relative, where or "<module>", child.attr))
            elif isinstance(child, ast.Name) and child.id in names:
                found.add((relative, where or "<module>", names[child.id]))
            visit(child, inner)

    visit(tree, "")
    return found


class GuardCallersTests(unittest.TestCase):
    def test_every_caller_of_the_removal_guards_is_judged(self):
        found = set()
        for path in sorted(CORE.rglob("*.py")):
            relative = path.relative_to(CORE).as_posix()
            found |= _references(relative, ast.parse(path.read_text(encoding="utf-8")))
        self.assertEqual(sorted(found - set(JUDGED)), [], "a caller not judged: judge it and add it to JUDGED")
        self.assertEqual(sorted(set(JUDGED) - found), [], "a judged caller is gone: take it out of JUDGED")


if __name__ == "__main__":
    unittest.main()
