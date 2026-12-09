from __future__ import annotations

import sqlite3
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

import watcher


class FakeNotifier:
    def __init__(self, undeletable_below: int = 0, gone: set[int] | None = None):
        self.next_id = 1000
        self.sent: list[dict] = []
        self.deleted: list[int] = []
        self.undeletable_below = undeletable_below
        self.gone = gone or set()
        self.last_delete_error = ""

    def send_car(self, car, search_name, note="", **kw):
        self.next_id += 1
        self.sent.append({"lot": car["lot"], **kw})
        return {"chat": "-100", "message_id": self.next_id, "kind": "photo"}

    def delete(self, msg):
        mid = int(msg["message_id"])
        if mid in self.gone:
            self.last_delete_error = "Bad Request: message to delete not found"
            return False
        if mid < self.undeletable_below:
            self.last_delete_error = "Bad Request: message can't be deleted"
            return False
        self.deleted.append(mid)
        return True


class TestRepost(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = watcher.Store(Path(self.tmp.name) / "seen.db")
        self.search = watcher.Search(name="Q5", make="Audi", model="Q5")
        patcher = mock.patch.object(watcher.time, "sleep", lambda s: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def add(self, lot: str, mid: int, sent_ts: float | None) -> None:
        self.store.save_post(search="Q5", lot=lot, source="bidcars", chat="-100", message_id=mid, kind="photo",
                             key="k", end_ts=None, last_seen=time.time(), sent_ts=sent_ts)

    def alive(self, *lots: str) -> dict:
        return {("Q5", lot): (self.search, {"lot": lot, "name": "2021 Audi Q5"}) for lot in lots}

    def test_old_offer_is_reposted_silently_and_old_deleted(self) -> None:
        self.add("1", 500, time.time() - 37 * 3600)
        self.add("2", 501, time.time() - 3600)  # świeża - bez zmian
        n = FakeNotifier()
        self.assertEqual(watcher._repost_due(n, self.store, self.alive("1", "2")), 1)
        self.assertTrue(n.sent[0]["silent"])
        self.assertEqual(n.deleted, [500])
        post = self.store.get_post("Q5", "1")
        self.assertEqual(post["message_id"], 1001)
        self.assertGreater(post["sent_ts"], time.time() - 60)

    def test_legacy_posts_newest_first_and_too_old_skipped(self) -> None:
        for lot, mid in (("a", 300), ("b", 400), ("c", 600), ("d", 700)):
            self.add(lot, mid, None)  # sprzed zmiany - bez daty wysłania
        n = FakeNotifier(undeletable_below=650)
        watcher._repost_due(n, self.store, self.alive("a", "b", "c", "d"))
        self.assertEqual(n.deleted[0], 700)  # najnowsza najpierw
        self.assertEqual(self.store.get_post("Q5", "c")["sent_ts"], watcher.UNDELETABLE)
        # starsze od pierwszej nieusuwalnej nie są już nawet próbowane
        self.assertEqual(len(n.sent), 2)
        self.assertEqual(self.store.get_post("Q5", "a")["sent_ts"], watcher.UNDELETABLE)
        self.assertIn(1002, n.deleted)  # nowa kopia nieusuwalnej oferty od razu skasowana

    def test_manually_deleted_post_is_dropped(self) -> None:
        self.add("1", 500, time.time() - 40 * 3600)
        n = FakeNotifier(gone={500})
        watcher._repost_due(n, self.store, self.alive("1"))
        self.assertIsNone(self.store.get_post("Q5", "1"))

    def test_hidden_and_limit(self) -> None:
        for i in range(5):
            self.add(str(i), 500 + i, time.time() - 40 * 3600)
        self.store.set("hidden:0", "1")
        n = FakeNotifier()
        self.assertEqual(watcher._repost_due(n, self.store, self.alive(*map(str, range(5))), limit=2), 2)
        self.assertNotIn("0", [s["lot"] for s in n.sent])

    def test_migration_adds_column(self) -> None:
        path = Path(self.tmp.name) / "old.db"
        db = sqlite3.connect(path)
        db.execute("CREATE TABLE posts (search TEXT NOT NULL, lot TEXT NOT NULL, source TEXT NOT NULL, chat TEXT NOT NULL,"
                   " message_id INTEGER NOT NULL, kind TEXT NOT NULL, key TEXT, end_ts REAL, last_seen REAL NOT NULL,"
                   " PRIMARY KEY (search, lot))")
        db.execute("INSERT INTO posts VALUES ('Q5','9','bidcars','-100',5,'photo','k',NULL,1)")
        db.commit()
        db.close()
        st = watcher.Store(path)
        self.assertIsNone(st.get_post("Q5", "9")["sent_ts"])


if __name__ == "__main__":
    unittest.main()
