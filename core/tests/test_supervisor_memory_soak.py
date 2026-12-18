"""The idle supervisor's memory stays flat over thousands of ticks (1.3.1 regression test).

A 1.3.0 supervisor left idle for 7 days with its pendant out of range reached 2.2 GB: the
device runtime thread never drained what bleak autoreleased for each Bluetooth
advertisement, and PyObjC 12.2.1 leaked each advertisement's NSData besides (see
``escuchito_core/objc_memory.py``). ``soak_supervisor_memory`` runs the real supervisor
loop and device runtime against bleak's real CoreBluetooth code with synthetic
advertisements, in a fresh process per mode so nothing else in the suite is measured.

BOTH MODES RUN, every time. ``broken`` (the 1.3.0 shape) must grow, or the soak no longer
exercises the path that leaked and a flat ``fixed`` would prove nothing.

Measured on an M-series test Mac, 3,000 ticks and about 12,500 measured advertisements:
broken grew 46.5 MB native (3,694 B per advertisement) and 16.1 MB of Python objects
(1,297 B), 70.4 MB of footprint; fixed grew 32 KB native (2.7 B), 6 KB Python, 48 KB of
footprint. The limits below sit an order of magnitude from both.

``ESCUCHITO_SOAK_TICKS`` lengthens the run (default 3000).
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests._objc_churn import objc_available

CORE = Path(__file__).resolve().parents[1]
TICKS = int(os.environ.get("ESCUCHITO_SOAK_TICKS", "3000"))
MIB = 1024 * 1024


def _soak_possible() -> bool:
    return objc_available() and importlib.util.find_spec("bleak") is not None and \
        importlib.util.find_spec("CoreBluetooth") is not None


@unittest.skipUnless(_soak_possible(), "needs macOS with PyObjC and bleak's CoreBluetooth backend")
class IdleSupervisorMemorySoakTests(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="escuchito-soak-results-")
        env = dict(os.environ, PYTHONPATH=str(CORE))
        procs = {}
        for mode in ("fixed", "broken"):
            out = Path(cls._tmp.name) / f"{mode}.json"
            procs[mode] = (out, subprocess.Popen(
                [sys.executable, "-m", "tests.soak_supervisor_memory", "--mode", mode,
                 "--ticks", str(TICKS), "--json", str(out)],
                cwd=CORE, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            ))
        cls.results = {}
        try:
            for mode, (out, proc) in procs.items():
                _stdout, stderr = proc.communicate(timeout=900)
                if proc.returncode != 0:
                    raise AssertionError(f"{mode} soak exited {proc.returncode}:\n{stderr[-4000:]}")
                cls.results[mode] = json.loads(out.read_text())
        except BaseException:
            # unittest skips tearDownClass when setUpClass raises: stop and reap every soak
            # (closing its pipes), and remove the results folder, here, whatever fails.
            try:
                for _out, proc in procs.values():
                    try:
                        if proc.poll() is None:
                            proc.kill()
                        proc.communicate(timeout=30)
                    except Exception:  # noqa: BLE001 - reap the rest regardless
                        pass
            finally:
                cls._tmp.cleanup()
            raise

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def _summary(self, mode):
        return {k: v for k, v in self.results[mode].items() if k != "samples"}

    def test_both_modes_ran_the_whole_soak(self):
        for mode in ("fixed", "broken"):
            r = self.results[mode]
            self.assertEqual(r["ticks"], TICKS, mode)
            # Enough advertisements to matter: production hears about one a second.
            self.assertGreater(r["measured_ads"], TICKS, self._summary(mode))

    def test_the_1_3_0_shape_still_leaks_so_the_soak_still_measures(self):
        r = self.results["broken"]
        self.assertGreater(r["native_bytes_per_ad"], 1000, self._summary("broken"))
        self.assertGreater(r["python_bytes_per_ad"], 300, self._summary("broken"))
        self.assertGreater(r["footprint_bytes_growth"], 32 * MIB, self._summary("broken"))

    def test_the_fixed_supervisor_stays_flat(self):
        r = self.results["fixed"]
        summary = self._summary("fixed")
        self.assertLess(r["native_bytes_per_ad"], 64, summary)
        self.assertLess(r["python_bytes_per_ad"], 32, summary)
        self.assertLess(r["native_bytes_per_tick"], 1024, summary)
        self.assertLess(r["python_bytes_per_tick"], 512, summary)
        self.assertLess(r["native_bytes_growth"], 4 * MIB, summary)
        self.assertLess(r["python_bytes_growth"], 1 * MIB, summary)
        self.assertLess(r["footprint_bytes_growth"], 16 * MIB, summary)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
