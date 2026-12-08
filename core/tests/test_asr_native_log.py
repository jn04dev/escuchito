"""A continued line of the engine's log keeps the level of the line it continues (lane L33,
L05 row 5): a warning's second line is part of the warning, not detail."""
import logging
import unittest

from escuchito_core.asr import transcribe_cpp_backend as backend

NAME = "escuchito_core.asr.transcribe_cpp_backend.native"


class ContinuedLineTest(unittest.TestCase):
    def test_a_continued_line_is_logged_at_the_level_of_the_line_before_it(self):
        with self.assertLogs(NAME, logging.DEBUG) as logs:
            for level, text in ((2, "odd input\n"), (5, "  at piece 3\n"), (3, "failed y\n"),
                                (5, "  because z\n"), (1, "loaded kernel\n"), (5, "  more\n")):
                backend._route_native_log(level, text)
        self.assertEqual([(r.levelname, r.getMessage()) for r in logs.records],
                         [("WARNING", "odd input"), ("WARNING", "  at piece 3"), ("ERROR", "failed y"),
                          ("ERROR", "  because z"), ("DEBUG", "loaded kernel"), ("DEBUG", "  more")])


if __name__ == "__main__":
    unittest.main()
