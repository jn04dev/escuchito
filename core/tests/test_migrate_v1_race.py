"""DS-1 (lane L02's deferred row 19, queued to lane L04): two processes migrating one new
store at once.

Process B builds the base schema of a store at ``user_version`` 0 and is held, in a real
child process, just before it stamps version 1. Process A (this test) opens the same store,
migrates it to version 6 and writes a recording the way 1.0.0 does: transcribed, its audio
still to keep (``kept_audio_state`` NULL). Then B goes on. B must not stamp 1 over A's 6:
that would replay versions 2 to 6, and version 6 marks every transcribed segment whose
audio is still to keep as ``legacy`` (AUD-10), so that recording's audio would never be
kept and its speakers never labelled.
"""
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path

from escuchito_core.db import migrations

CORE = Path(__file__).resolve().parents[1]
NOW = "2026-11-20T12:00:00+00:00"
# Process B: argv is the store. It prints "built" once the base schema is in place, waits
# for a line on stdin, then finishes ``migrate`` and prints the version it returned.
HELD = """
import sys
from escuchito_core.db import migrations
conn = migrations.connect(sys.argv[1])
build = migrations.MIGRATIONS[1]
def held(c):
    build(c)
    print("built", flush=True)
    sys.stdin.readline()
migrations.MIGRATIONS[1] = held
print(migrations.migrate(conn), flush=True)
"""


class TwoProcessesMigrateANewStoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Path(tmp.name) / "home" / "escuchito.db"
        self.store.parent.mkdir()

    def start_held(self):
        child = subprocess.Popen([sys.executable, "-c", HELD, str(self.store)], cwd=CORE,
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True)
        watchdog = threading.Timer(120, child.kill)
        watchdog.start()
        self.addCleanup(watchdog.cancel)
        self.addCleanup(lambda: child.poll() is None and child.kill())
        line = child.stdout.readline().strip()
        if line != "built":   # read stderr only now: it ends only when the child does
            child.kill()
            self.fail(f"the held process printed {line!r}: {child.stderr.read()}")
        return child

    def test_the_second_process_stamps_nothing_over_a_store_the_first_moved_to_6(self):
        child = self.start_held()
        with closing(migrations.open_db(self.store)) as conn:   # process A
            self.assertEqual(migrations._user_version(conn), migrations.SCHEMA_VERSION)
            session = conn.execute(
                "INSERT INTO sessions(uuid,kind,status,started_at,created_at,updated_at) "
                "VALUES ('s-1','live','ended',?,?,?)", (NOW, NOW, NOW)).lastrowid
            segment = conn.execute(
                "INSERT INTO segments(session_id,seq,source,status,started_at,start_reason) "
                "VALUES (?,0,'mic','transcribed',?,'user_start')", (session, NOW)).lastrowid
        out, err = child.communicate("go\n", timeout=120)
        self.assertEqual(child.returncode, 0, err)
        self.assertEqual(out.strip(), str(migrations.SCHEMA_VERSION))
        with closing(migrations.connect(self.store)) as conn:
            self.assertEqual(migrations._user_version(conn), migrations.SCHEMA_VERSION)
            kept = conn.execute("SELECT kept_audio_state FROM segments WHERE id=?",
                                (segment,)).fetchone()[0]
            speakers = conn.execute("SELECT speakers_status FROM sessions WHERE id=?",
                                    (session,)).fetchone()[0]
        self.assertEqual((kept, speakers), (None, None))

    def test_a_store_still_at_0_is_stamped_and_migrated_by_the_held_process(self):
        child = self.start_held()
        out, err = child.communicate("go\n", timeout=120)
        self.assertEqual(child.returncode, 0, err)
        self.assertEqual(out.strip(), str(migrations.SCHEMA_VERSION))
        with closing(migrations.connect(self.store)) as conn:
            self.assertEqual(migrations._user_version(conn), migrations.SCHEMA_VERSION)


    def test_migrate_returns_the_version_it_leaves_when_a_newer_binary_got_there_first(self):
        # L02 deferred row 7: the docstring promises the effective user_version; the early
        # returns of _apply_version leave a store another process moved past SCHEMA_VERSION.
        child = self.start_held()
        newer = migrations.SCHEMA_VERSION + 1
        with closing(migrations.open_db(self.store)) as conn:   # process A, then a newer binary
            conn.execute(f"PRAGMA user_version = {newer}")
        out, err = child.communicate("go\n", timeout=120)
        self.assertEqual(child.returncode, 0, err)
        self.assertEqual(out.strip(), str(newer))
        with closing(migrations.connect(self.store)) as conn:
            self.assertEqual(migrations._user_version(conn), newer)

if __name__ == "__main__":
    unittest.main()
