"""build/research/engine/run_mlx.py runs the 0.2.x engine from an export of 0.2.x's source;
given a core that has no MLX backend, it says so and stops (lane L33, L05 row 6)."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "build" / "research" / "engine" / "run_mlx.py"


class RunMlxTest(unittest.TestCase):
    def test_a_core_without_the_mlx_backend_is_refused_with_a_reason(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out.json"
            run = subprocess.run([sys.executable, "-I", str(SCRIPT), str(REPO / "core"), str(Path(tmp) / "a.wav"),
                                  str(out)], capture_output=True, text=True, timeout=60)
            self.assertEqual(run.returncode, 2, run.stderr)
            self.assertIn("0.2.x", run.stderr)
            self.assertNotIn("Traceback", run.stderr)
            self.assertFalse(out.exists())


if __name__ == "__main__":
    unittest.main()
