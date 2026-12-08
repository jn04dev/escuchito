"""Where a delete can come from, read off the shipping source (rulings 9 and 11).

The behaviour tests show that no delete goes out without a confirm. These read the code
under ``core/escuchito_core`` so that a second way to delete cannot be added quietly:
the delete byte is named in one place, built in one place, sent in one place, and asked
for from one place; CLEAR is never spelled; and only one site enqueues ``empty_pendant``.
"""
import ast
import re
import unittest
from pathlib import Path

import escuchito_core

ROOT = Path(escuchito_core.__file__).parent
PROTOCOL = ROOT / "capture" / "device_sync" / "protocol.py"


def _sources():
    return {path: path.read_text() for path in sorted(ROOT.rglob("*.py"))}


def _rel(path: Path) -> str:
    return str(path.relative_to(ROOT))


def _calls(tree, name):
    """(call node, enclosing function name) for every call of ``*.name(...)`` or ``name(...)``."""
    found = []

    def visit(node, function):
        for child in ast.iter_child_nodes(node):
            inner = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else function
            if isinstance(child, ast.Call):
                func = child.func
                called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
                if called == name:
                    found.append((child, function))
            visit(child, inner)
    visit(tree, None)
    return found


def _names(node) -> set:
    return {n.attr if isinstance(n, ast.Attribute) else n.id
            for n in ast.walk(node) if isinstance(n, (ast.Attribute, ast.Name))}


class SourceScanTest(unittest.TestCase):
    def setUp(self):
        self.sources = _sources()
        self.trees = {path: ast.parse(text) for path, text in self.sources.items()}

    def test_cmd_delete_is_used_at_exactly_one_site_outside_protocol(self):
        uses = [(_rel(path), n.lineno) for path, tree in self.trees.items() if path != PROTOCOL
                for n in ast.walk(tree)
                if isinstance(n, (ast.Attribute, ast.Name))
                and (n.attr if isinstance(n, ast.Attribute) else n.id) == "CMD_DELETE"]
        self.assertEqual(len(uses), 1, uses)
        self.assertEqual(uses[0][0], "capture/device_sync/storage_sync.py")

    def test_0x12_is_spelled_only_in_protocol_and_0x13_nowhere(self):
        for path, text in self.sources.items():
            if path != PROTOCOL:
                self.assertIsNone(re.search(r"0x12\b", text, re.I), _rel(path))
                self.assertNotIn("\\x12", text, _rel(path))
            self.assertIsNone(re.search(r"0x13\b", text, re.I), _rel(path))
            self.assertNotIn("\\x13", text, _rel(path))

    def test_only_storage_sync_command_writes_the_storage_command_characteristic(self):
        writers = []
        for path, tree in self.trees.items():
            for call, function in _calls(tree, "write_gatt_char"):
                target = call.args[0] if call.args else None
                if target is None or "CMD_CHAR" in _names(target) or (
                        isinstance(target, ast.Constant) and "30295781" in str(target.value)):
                    writers.append((_rel(path), function))
        self.assertEqual(writers, [("capture/device_sync/storage_sync.py", "_command")])
        uuid_sites = [_rel(p) for p, text in self.sources.items() if "30295781" in text]
        self.assertEqual(uuid_sites, ["capture/device_sync/protocol.py"])

    def test_the_delete_method_is_called_from_exactly_one_site(self):
        callers = [(_rel(path), function) for path, tree in self.trees.items()
                   for _call, function in _calls(tree, "delete_index_zero")]
        self.assertEqual(callers, [("capture/device_sync/empty_driver.py", "_delete")])

    def test_empty_pendant_is_enqueued_from_exactly_one_site(self):
        sites = []
        for path, tree in self.trees.items():
            for call, function in _calls(tree, "enqueue"):
                kinds = [a.value for a in call.args if isinstance(a, ast.Constant)]
                if "empty_pendant" in kinds:
                    sites.append((_rel(path), function))
        self.assertEqual(sites, [("empty_service.py", "_start")])
