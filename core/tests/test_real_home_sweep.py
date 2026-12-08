"""The differential sweep (``tests._home_sweep``) at the head, in the suite.

The suite judges this tree alone against the oracle; the lane's done-check runs the same
sweep with ``main`` and the last gated head beside it (see ``tests._home_sweep``). The
seeds are the pinned ones and one fresh one, and every failure prints its seed.
"""
import sys
import unittest
from pathlib import Path

from tests import _home_sweep

CORE = Path(__file__).resolve().parents[1]


class SweepTest(unittest.TestCase):
    def test_sweep_against_the_oracle(self):
        seeds = _home_sweep.seeds_for_run()
        failures = _home_sweep.sweep({"head": CORE}, seeds, log=sys.stderr)
        self.assertEqual(failures, [], f"{len(failures)} sweep failure(s); seeds {seeds}")


if __name__ == "__main__":
    unittest.main()
