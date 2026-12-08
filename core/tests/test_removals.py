"""REM-1 to REM-3: the removed modules are gone and nothing can reach them.

The import-graph search reads every module of the package with ``ast`` (no import runs),
resolves relative imports, and looks for a path from any module to a removed one. It is
checked against a planted import first, so a search that finds nothing means something.
"""
import ast
import importlib.util
import tempfile
import unittest
from pathlib import Path

CORE = Path(__file__).resolve().parents[1]
PACKAGE = "escuchito_core"
REMOVED = ("jev", "retention", "decisions", "taxonomy")


def module_name(root: Path, path: Path) -> str:
    parts = list(path.relative_to(root).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def import_graph(root: Path, package: str) -> dict:
    """Module -> the package modules it imports (``from x import y`` counts x and x.y)."""
    graph = {}
    for path in sorted((root / package).rglob("*.py")):
        name = module_name(root, path)
        here = name if path.name == "__init__.py" else name.rpartition(".")[0]
        edges = set()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                edges.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                base = node.module or ""
                if node.level:
                    anchor = here.split(".")[: len(here.split(".")) - node.level + 1]
                    base = ".".join(anchor + ([base] if base else []))
                edges.add(base)
                edges.update(f"{base}.{alias.name}" for alias in node.names)
        graph[name] = {e for e in edges if e == package or e.startswith(package + ".")}
    return graph


def paths_to(graph: dict, targets: set) -> list:
    """Every (start, target) where target is reachable from start."""
    found = []
    for start in graph:
        seen, stack = set(), [start]
        while stack:
            node = stack.pop()
            for nxt in graph.get(node, ()):
                if nxt in targets:
                    found.append((start, nxt))
                if nxt not in seen:
                    seen.add(nxt)
                    stack.append(nxt)
    return found


class ImportGraphTests(unittest.TestCase):
    def test_the_search_finds_a_planted_import(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pkg" / "sub").mkdir(parents=True)
            for rel, text in {"pkg/__init__.py": "", "pkg/sub/__init__.py": "",
                              "pkg/a.py": "from .sub import b\n",
                              "pkg/sub/b.py": "from .. import jev\n",
                              "pkg/jev.py": ""}.items():
                (root / rel).write_text(text)
            found = paths_to(import_graph(root, "pkg"), {"pkg.jev"})
            self.assertIn(("pkg.a", "pkg.jev"), found)
            self.assertIn(("pkg.sub.b", "pkg.jev"), found)

    def test_no_module_reaches_a_removed_module(self):
        graph = import_graph(CORE, PACKAGE)
        self.assertGreater(len(graph), 100)
        self.assertEqual(paths_to(graph, {f"{PACKAGE}.{name}" for name in REMOVED}), [])

    def test_the_removed_modules_are_gone(self):
        for name in REMOVED:
            with self.subTest(name=name):
                self.assertIsNone(importlib.util.find_spec(f"{PACKAGE}.{name}"))

    def test_no_shipped_module_names_the_jev_host(self):
        hits = [str(p) for p in (CORE / PACKAGE).rglob("*.py")
                if "typesafe" in p.read_text(encoding="utf-8")]
        self.assertEqual(hits, [])


if __name__ == "__main__":
    unittest.main()
