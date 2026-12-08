"""Two apps on one store while one of them deletes voiceprints (SPK-16: a voiceprint the
user deletes stays deleted; final 5 adversarial gate, ADV5-1; ruling ADV5-R).

The desktop app and a client app (``escuchito_core app --client``) each have their own
speaker Undo (``edits.Editor``); the store's record (``stale_clips.HELD``) says which Undo
can still run. Another app can get in only between the client's transactions, so the
desktop edits each time the client asks for the store's write lock (``at_lock_ask``: the
client's connection beginning a write transaction, before it waits for the lock). Real
handlers, a scratch-home store and synthetic voiceprints."""
import threading
import unittest

from escuchito_core import services
from escuchito_core.db import open_db
from escuchito_core.speakers import edits, people_service, service, stale_clips

from tests._voices_fakes import VoicesTestCase


class TwoAppsTestCase(VoicesTestCase):
    """``call`` is the desktop app; ``client`` a second app on the same store."""

    def setUp(self):
        super().setUp()
        self.at_lock_ask = None
        self.lock_ask_errors = []
        self.client_ctx = services.ServiceContext(
            conn=self._client_conn, paths=lambda: self.paths, settings=lambda: self.settings,
            jobs=None, push=lambda *a: None, blocked_reason=lambda: None, stop=threading.Event())
        self.client_handlers = {**service.handlers(self.client_ctx), **people_service.handlers(self.client_ctx)}
        self.sid, (self.one, self.two, self.three) = self.labelled([[(0, 40)], [(40, 80)], [(80, 120)]])
        self.a = self.call("speakers.name", {"speaker_id": self.one, "name": "Person A"})["person_id"]
        self.b = self.call("speakers.name", {"speaker_id": self.two, "name": "Person B"})["person_id"]
        self.from_a = self.stored_print(self.a, self.one)
        self.from_b = self.stored_print(self.b, self.two, voice=1)

    def _client_conn(self):
        conn = open_db(self.paths.store)
        conn.set_trace_callback(self._trace)
        return conn

    def _trace(self, sql):
        if self.at_lock_ask is not None and sql.lstrip().upper().startswith("BEGIN IMMEDIATE"):
            try:   # sqlite3 drops what a trace callback raises
                self.at_lock_ask()
            except BaseException as exc:
                self.lock_ask_errors.append(exc)

    def client(self, method, params=None):
        return self.client_handlers[method](params)

    def desktop_edits_at_each_lock_ask(self, changes) -> list:
        """Each time the client asks for the write lock, the desktop makes the next of
        ``changes`` (``(method, params)``); returns the list of those made."""
        left, made = list(changes), []

        def edit():
            if left:
                method, params = left.pop(0)
                self.call(method, params)
                made.append((method, params))
        self.at_lock_ask = edit
        self.addCleanup(setattr, self, "at_lock_ask", None)
        return made

    def client_call_with_desktop_edits(self, method, params, changes) -> list:
        made = self.desktop_edits_at_each_lock_ask(changes)
        self.client(method, params)
        self.at_lock_ask = None
        self.assertEqual(self.lock_ask_errors, [])
        self.assertTrue(made, "the desktop made no edit while the client asked for the write lock")
        return made

    def undone(self, call) -> bool:
        """Whether ``call``'s app undoes its last edit of the recording (False: refused)."""
        try:
            call("speakers.undo", {"session_id": self.sid})
        except ValueError:
            return False
        return True


class DeleteAllSavedVoicesTests(TwoAppsTestCase):
    def test_an_unname_by_another_app_while_it_runs_cannot_bring_a_voiceprint_back(self):
        self.client_call_with_desktop_edits("people.delete_voiceprints", {"confirm": True}, [
            ("speakers.unname", {"speaker_id": self.one}), ("speakers.unname", {"speaker_id": self.two})])
        undone = self.undone(self.call)
        self.assertEqual(self.prints(), [], "the desktop's Undo brought a deleted voiceprint back")
        self.assertFalse(undone, "the desktop's Undo ran after all saved voices were deleted")

    def test_a_move_by_another_app_while_it_runs_cannot_bring_a_voiceprint_back(self):
        turn_of = {k: self.conn.execute("SELECT id FROM speaker_turns WHERE speaker_id = ?", (k,)).fetchone()[0]
                   for k in (self.one, self.two)}
        self.client_call_with_desktop_edits("people.delete_voiceprints", {"confirm": True}, [
            ("speakers.move_turn", {"turn_id": turn_of[k], "to_speaker_id": self.three})
            for k in (self.one, self.two)])
        undone = self.undone(self.call)
        self.assertEqual(self.prints(), [], "the desktop's Undo brought a deleted voiceprint back")
        self.assertFalse(undone, "the desktop's Undo ran after all saved voices were deleted")

    def test_with_no_edit_in_between_it_deletes_every_voiceprint_and_ends_every_undo(self):
        self.call("speakers.unname", {"speaker_id": self.two})   # the desktop's Undo holds Person B's
        self.assertEqual(self.client("people.delete_voiceprints", {"confirm": True}), {"voiceprints": 1})
        self.assertFalse(self.undone(self.call))
        self.client("speakers.unname", {"speaker_id": self.one})   # the client's own Undo, nothing held
        self.assertEqual(self.client("people.delete_voiceprints", {"confirm": True}), {"voiceprints": 0})
        self.assertFalse(self.undone(self.client))
        self.assertEqual(self.prints(), [])
        self.assertEqual([p["id"] for p in self.people()], [self.a, self.b])

    def test_the_app_that_deletes_keeps_no_copy_of_a_deleted_voiceprint_for_its_undo(self):
        self.client("speakers.unname", {"speaker_id": self.two})   # its Undo holds Person B's
        self.client("people.delete_voiceprints", {"confirm": True})
        self.assertIsNone(edits.editor_for(self.client_ctx)._undo)   # ruling ADV5-R: the local Undo is cleared

    def test_an_edit_after_it_can_be_undone_and_restores_nothing_it_deleted(self):
        self.client("people.delete_voiceprints", {"confirm": True})
        later = [self.stored_print(self.a, self.one), self.stored_print(self.b, self.two, voice=1)]
        for call, speaker in ((self.call, self.one), (self.client, self.two)):
            with self.subTest(app="desktop" if call is self.call else "client"):
                call("speakers.unname", {"speaker_id": speaker})
                self.assertTrue(self.undone(call))
                self.assertEqual([p["id"] for p in self.prints()], later)

    def refuse_deletes_from(self, table):
        """The store refuses the next delete from ``table`` (as a full disk would)."""
        self.conn.execute(f"CREATE TRIGGER refused BEFORE DELETE ON {table} "
                          "BEGIN SELECT RAISE(ABORT, 'refused by the test'); END")
        self.addCleanup(self.conn.execute, "DROP TRIGGER IF EXISTS refused")

    def failed_delete(self):
        """The client's last edit holds Person B's voiceprint; its delete then fails."""
        self.client("speakers.unname", {"speaker_id": self.two})
        self.refuse_deletes_from("voiceprints")
        with self.assertRaises(Exception):
            self.client("people.delete_voiceprints", {"confirm": True})
        self.conn.execute("DROP TRIGGER refused")
        self.assertEqual([p["id"] for p in self.prints()], [self.from_a], "the failed delete deleted something")

    def test_a_failed_delete_leaves_the_record_and_the_undo_agreeing(self):
        self.failed_delete()
        record = stale_clips.held(self.conn) is not None
        self.assertEqual(record, self.undone(self.client), "the store's record and the client's Undo disagree")

    def test_a_failed_delete_keeps_the_undo_of_the_last_edit(self):
        self.failed_delete()
        self.assertTrue(self.undone(self.client), "a delete that deleted nothing ended the Undo")
        self.assertEqual([p["id"] for p in self.prints()], [self.from_a, self.from_b])

    def test_its_undo_lock_is_free_while_it_waits_for_the_write_lock(self):
        asked, answers, done = threading.Event(), [], []
        self.at_lock_ask = asked.set
        self.conn.execute("BEGIN IMMEDIATE")   # another writer holds the store's write lock
        try:
            deleting = threading.Thread(target=lambda: done.append(
                self.client("people.delete_voiceprints", {"confirm": True})))
            deleting.start()
            self.assertTrue(asked.wait(10), "the delete never asked for the write lock")
            probe = threading.Thread(target=lambda: answers.append(self.undone(self.client)))
            probe.start()
            probe.join(10)
            self.assertEqual(answers, [False], "the client's Undo waited while its delete waited for the store")
        finally:
            self.conn.execute("COMMIT")
        deleting.join(30)
        self.assertEqual(done, [{"voiceprints": 2}])


class DeletePersonTests(TwoAppsTestCase):
    """``people.delete`` keeps its own order (``forget``, then the delete): an Undo begun
    between them names, or holds a voiceprint of, the person it deletes, so it refuses."""

    def setUp(self):
        super().setUp()
        self.call("speakers.name", {"speaker_id": self.three, "person_id": self.a})
        self.from_a3 = self.stored_print(self.a, self.three, voice=2)

    def test_an_unname_by_another_app_while_it_runs_cannot_bring_the_persons_voiceprint_back(self):
        self.client_call_with_desktop_edits("people.delete", {"person_id": self.a}, [
            ("speakers.unname", {"speaker_id": self.one}), ("speakers.unname", {"speaker_id": self.three})])
        undone = self.undone(self.call)
        self.assertEqual([p["id"] for p in self.prints()], [self.from_b], "a deleted person's voiceprint came back")
        self.assertFalse(undone, "the desktop's Undo ran after the person was deleted")
        self.assertEqual([p["id"] for p in self.people()], [self.b])

    def test_with_no_edit_in_between_it_ends_every_undo(self):
        self.call("speakers.unname", {"speaker_id": self.two})
        self.assertEqual(self.client("people.delete", {"person_id": self.a}),
                         {"person_id": self.a, "speakers": 2, "voiceprints": 2})
        self.assertFalse(self.undone(self.call))
        self.assertEqual(self.prints(), [])

    def test_an_edit_after_it_can_be_undone_and_restores_nothing_it_deleted(self):
        self.client("people.delete", {"person_id": self.a})
        self.call("speakers.unname", {"speaker_id": self.two})
        self.assertTrue(self.undone(self.call))
        self.assertEqual([p["id"] for p in self.prints()], [self.from_b])
        self.assertEqual([p["id"] for p in self.people()], [self.b])

    def test_a_failed_delete_leaves_the_record_and_the_undo_agreeing(self):
        self.client("speakers.unname", {"speaker_id": self.two})
        self.conn.execute("CREATE TRIGGER refused BEFORE DELETE ON people "
                          "BEGIN SELECT RAISE(ABORT, 'refused by the test'); END")
        self.addCleanup(self.conn.execute, "DROP TRIGGER IF EXISTS refused")
        with self.assertRaises(Exception):
            self.client("people.delete", {"person_id": self.a})
        self.conn.execute("DROP TRIGGER refused")
        self.assertEqual([p["id"] for p in self.prints()], [self.from_a, self.from_a3])
        record = stale_clips.held(self.conn) is not None
        self.assertEqual(record, self.undone(self.client), "the store's record and the client's Undo disagree")


if __name__ == "__main__":
    unittest.main()
