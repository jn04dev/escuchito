"""The store's side-file names are defined once, in ``real_home_guard`` (lane L37, fix round
3, TH1 of the final round 1 thermo gate).

Four places name the files SQLite makes beside a store. Re-gate 1's X-RG1-1 was one of
them lacking ``-journal``, so each now takes the names from the two shared tuples, and this
test fails when one of the four writes a side-file name as a literal again. It reads the
four functions' code, not their behaviour: they import the tuples by name, so a patched
tuple would not reach them, and the behaviour each list gives is pinned by the lane's other
tests (``test_real_home_store_side_files``, ``_backup_rule``, ``_identity``).
"""
import ast
import inspect
import textwrap
import unittest

from escuchito_core import real_home_guard as guard
from escuchito_core.db import backup, migrations

PLACES = (migrations._refuse_store, backup._refuse_again, backup._side_file_may_hold_pages,
          guard._disk_refusal)
NAMES = ("-wal", "-shm", "-journal")


def literal_side_file_names(function):
    """Each string constant in ``function``'s code, its docstring left out, that names a side
    file."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(function))).body[0]
    body = tree.body[1:] if ast.get_docstring(tree) is not None else tree.body
    return [node.value for statement in body for node in ast.walk(statement)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
            and any(name in node.value for name in NAMES)]


class SideFileNamesTest(unittest.TestCase):
    def test_the_shared_tuples_cover_what_the_four_lists_covered(self):
        self.assertEqual(guard.STORE_SIDE_FILES, ("-wal", "-shm", "-journal"))
        self.assertEqual(guard.PAGE_SIDE_FILES, ("-wal", "-journal"))

    def test_no_place_names_a_side_file_by_a_literal(self):
        for function in PLACES:
            with self.subTest(place=f"{function.__module__}.{function.__name__}"):
                self.assertEqual(literal_side_file_names(function), [])


if __name__ == "__main__":
    unittest.main()
