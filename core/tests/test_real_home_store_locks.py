"""A connection the process holds keeps its SQLite locks through ``migrations.connect``
(lane L37, fix round 3, H1 of the final round 1 code-review gate).

SQLite locks a store with POSIX advisory (``fcntl``) locks, and POSIX drops every such lock
a process holds on a file when the process closes any descriptor of that file. A WAL
connection holds a shared lock on the store for as long as it is open; once that lock is
gone, another process that closes its last connection takes the store for its own, then
checkpoints and deletes ``-wal`` and ``-shm`` under the connection still open, and that
connection's next commit is lost. So nothing ``connect`` runs before SQLite opens the store
may open and close a descriptor of it. Production opens a second connection while the
first is held at every role start-up (``role_startup``, then a thread's ``open_db``).

Every check from outside runs in a child process. Each test runs in a debug build and in a
release build. The seam defaults and the account home the guard reads from the user
database are scratch folders, in the child processes too: no test here names or reads a
real path.
"""
import os
import sqlite3
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import escuchito_core
from escuchito_core.db import backup, migrations
from tests import _home_sweep_routes as rt
from tests.test_real_home_guard import SeamTestCase, run_as

CORE = str(Path(escuchito_core.__file__).resolve().parent.parent)
# SQLite's unix VFS: the shared lock range of the store (SHARED_FIRST, SHARED_SIZE).
SHARED_FIRST, SHARED_SIZE = 0x40000002, 510

LOCK_STATE = textwrap.dedent("""
    import fcntl, os, sys
    fd = os.open(sys.argv[1], os.O_RDWR)
    try:
        fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB, int(sys.argv[3]), int(sys.argv[2]), 0)
    except OSError:
        print("held")
    else:
        print("free")
""")
OPEN_AND_CLOSE = ("import sqlite3, sys; c = sqlite3.connect(sys.argv[1]); "
                  "c.execute('SELECT count(*) FROM lock_probe').fetchall(); c.close()")
ROWS = ("import sqlite3, sys; c = sqlite3.connect(sys.argv[1]); "
        "print(c.execute('SELECT count(*) FROM lock_probe').fetchone()[0]); c.close()")
# The gate's lossprobe.py: an app-like process holds a connection, opens and closes another
# (a per-call open), another role opens and closes one, then a row is committed and the
# process dies without closing.
CRASH = textwrap.dedent("""
    import os, pwd, subprocess, sys
    from pathlib import Path
    from types import SimpleNamespace
    core, store, release, seam_home, seam_tx, account, other = sys.argv[1:8]
    sys.path.insert(0, core)
    import escuchito_core
    from escuchito_core import config
    config._DEFAULT_HOME, config._DEFAULT_TRANSCRIPTS = Path(seam_home), Path(seam_tx)
    pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir=account)
    for key in (config.ENV_HOME, config.ENV_TRANSCRIPTS):
        os.environ.pop(key, None)
    escuchito_core.__version__ = "1.0.0" if release == "1" else "1.0.0-dev"
    if release == "1":
        sys.frozen = True
    from escuchito_core.db import migrations
    held = migrations.open_db(store)
    held.execute("SELECT count(*) FROM lock_probe").fetchall()
    migrations.open_db(store).close()
    subprocess.run([sys.executable, "-I", "-c", other, store], check=True)
    held.execute("INSERT INTO lock_probe VALUES (42)")
    os._exit(0)
""")


def _child(*argv):
    out = subprocess.run([sys.executable, "-I", "-B", *argv], capture_output=True, text=True,
                         timeout=60)
    if out.returncode:
        raise AssertionError(f"child failed ({out.returncode}): {out.stderr}")
    return out.stdout.strip()


class HeldConnectionCase(SeamTestCase):
    """A store at the newest version, in WAL mode, in an allowed home, with one table the
    tests write to."""

    def setUp(self):
        super().setUp()
        self.account = self.root / "acct"
        self.account.mkdir()
        self.enterContext(mock.patch("pwd.getpwuid",
                                     return_value=SimpleNamespace(pw_dir=str(self.account))))
        self.home = self.root / "h"
        self.home.mkdir()
        self.store = self.home / rt.STORE
        migrations.open_db(self.store).close()
        conn = sqlite3.connect(self.store)
        try:
            conn.execute("CREATE TABLE lock_probe(x)")
            conn.commit()
        finally:
            conn.close()
        self.held = migrations.open_db(self.store)
        self.addCleanup(self.held.close)
        self.held.execute("SELECT count(*) FROM lock_probe").fetchall()

    def lock_state(self):
        return _child("-c", LOCK_STATE, str(self.store), str(SHARED_FIRST), str(SHARED_SIZE))

    def connect_again(self):
        conn = migrations.connect(self.store)
        self.addCleanup(conn.close)
        conn.execute("SELECT count(*) FROM lock_probe").fetchall()


class DebugBuildHeldConnectionTest(HeldConnectionCase):
    def test_its_shared_lock_is_still_held(self):
        self.assertEqual(self.lock_state(), "held")
        self.connect_again()
        self.assertEqual(self.lock_state(), "held")

    def test_another_process_that_closes_leaves_the_wal_and_shm(self):
        self.connect_again()
        _child("-c", OPEN_AND_CLOSE, str(self.store))
        for side in ("-wal", "-shm"):
            self.assertTrue(os.path.exists(f"{self.store}{side}"), f"{side} was deleted")

    def test_a_row_it_then_commits_is_seen_by_another_process(self):
        self.connect_again()
        _child("-c", OPEN_AND_CLOSE, str(self.store))
        self.held.execute("INSERT INTO lock_probe VALUES (1)")
        self.assertEqual(_child("-c", ROWS, str(self.store)), "1")

    def test_a_row_it_commits_survives_a_crash(self):
        self.held.close()
        release = "1" if self.release == ("1.0.0", True) else "0"
        _child("-c", CRASH, CORE, str(self.store), release, str(self.default_home),
               str(self.default_tx), str(self.account), OPEN_AND_CLOSE)
        self.assertEqual(_child("-c", ROWS, str(self.store)), "1")


class ReleaseBuildHeldConnectionTest(DebugBuildHeldConnectionTest):
    release = ("1.0.0", True)


class ReleaseBuildReadsNoHeaderTest(HeldConnectionCase):
    """H1's belt: ``may_back_up``'s answer only feeds the backup folders' check, which is off
    in a release build, so a release build's ``connect`` does not read the store at all."""

    def test_a_release_build_calls_no_read(self):
        with run_as("1.0.0", True), mock.patch.object(backup, "_read",
                                                         return_value=(None, False)) as read:
            migrations.connect(self.store).close()
        read.assert_not_called()

    def test_a_debug_build_still_reads_the_header(self):
        with mock.patch.object(backup, "_read", wraps=backup._read) as read:
            migrations.connect(self.store).close()
        read.assert_called_once()
