"""The summary helper's reply is read as UTF-8, whatever the locale (SUM-1, SUM-5).

The helper writes JSON, which is UTF-8. A non-UTF-8 locale must not fail a piece whose
reply holds non-ASCII text, and bytes that are not UTF-8 make the piece not summarised,
never an exception of another kind. Through a real stand-in process that writes the bytes
it is told to. Synthetic text only.
"""
import json
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from escuchito_core import summary_helper

GOOD = {"title": "T", "summary": "S", "topics": [], "participants": []}


class ReplyEncodingTests(unittest.TestCase):
    """A real stand-in process that writes the bytes it is told to, in a non-UTF-8 locale."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="escuchito-summary-reply-")
        self.addCleanup(folder.cleanup)
        self.helper = Path(folder.name) / "helper"
        self.helper.write_text(
            f"#!{sys.executable}\nimport sys\nsys.stdin.read()\n"
            f"sys.stdout.buffer.write(bytes.fromhex(open({str(self.helper) + '.out'!r}).read()))\n",
            encoding="utf-8")
        self.helper.chmod(self.helper.stat().st_mode | stat.S_IXUSR)

    def call(self, out):
        Path(str(self.helper) + ".out").write_text(out.hex(), encoding="utf-8")
        with mock.patch("locale.getpreferredencoding", return_value="ascii"), \
                mock.patch("locale.getencoding", return_value="ascii"):
            return summary_helper.call("the PIECE1 part", "es", helper=self.helper, timeout=30)

    def test_non_ascii_text_is_read_as_utf_8_in_a_non_utf_8_locale(self):
        for text in ("canción", "Ñandú, pingüino", "日本語のまとめ", "emoji \U0001F600"):
            with self.subTest(text=text):
                reply = {**GOOD, "title": text, "summary": text, "topics": [text]}
                self.assertEqual(self.call(json.dumps(reply, ensure_ascii=False).encode("utf-8")), reply)

    def test_a_reply_that_is_not_utf_8_is_not_summarised(self):
        for out in (b'{"title": "\xff", "summary": "S", "topics": [], "participants": []}',
                    b'\xc3\x28', b'\xed\xa0\x80'):
            with self.subTest(out=out), self.assertRaises(summary_helper.NotSummarised):
                self.call(out)


if __name__ == "__main__":
    unittest.main()
