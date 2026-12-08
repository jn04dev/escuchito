"""``logsetup.install`` when PD-5's guard refuses the role's log file (lane L02's deferred
row 17): file logging is off, as for an unwritable folder, and the warning names the file
that was refused, not its folder.

The defaults are injected into a temporary folder (``SeamTestCase``); the link points into
the injected default home, never the real one.
"""
import io
import logging
import unittest

from escuchito_core import config, logsetup
from tests.test_real_home_guard import SeamTestCase, run_as


class RefusedLogFileWarningTest(SeamTestCase):
    def test_the_warning_names_the_refused_log_file(self):
        home = self.root / "scratch" / "home"
        (home / "logs").mkdir(parents=True)
        with run_as("1.0.0", True):   # built before the link, as a role builds it at start
            paths = config.Paths(home=home, transcripts_dir=self.root / "scratch" / "tx")
            log_file = paths.log_file("record")
        (self.default_home / "logs").mkdir()
        (self.default_home / "logs" / "record.log").write_text("synthetic\n", encoding="utf-8")
        log_file.symlink_to(self.default_home / "logs" / "record.log")
        stream = io.StringIO()
        try:
            logger = logsetup.install("record", paths, stream=stream)
            self.assertFalse(any(isinstance(h, logging.FileHandler) for h in logger.handlers))
        finally:
            logsetup.uninstall()
        warning = stream.getvalue()
        self.assertIn(f"file logging unavailable at {log_file} (", warning)
        self.assertEqual((self.default_home / "logs" / "record.log").read_text(encoding="utf-8"),
                         "synthetic\n")


if __name__ == "__main__":
    unittest.main()
