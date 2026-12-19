"""Store tests: memory, file and SQLite stores behave the same way."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from typing import Any
from unittest import mock

from seller360_site import FileStore, MemoryStore, SQLiteStore, Store


class StoreContract:
    """Shared checks run against every store implementation."""

    def make(self) -> Store:
        raise NotImplementedError

    def test_get_set(self) -> None:
        store = self.make()
        self.assertIsNone(store.get("stock:1"))
        store.set("stock:1", 3)
        store.set("stock:1", 4)
        self.assertEqual(store.get("stock:1"), 4)

    def test_lock_returns_result_and_is_reentrant(self) -> None:
        store = self.make()

        def inner() -> int:
            store.set("k", 7)
            return store.lock("k", lambda: store.get("k") or 0) + 1

        self.assertEqual(store.lock("k", inner), 8)

    def test_lock_releases_on_error(self) -> None:
        store = self.make()

        def boom() -> None:
            raise RuntimeError("x")

        with self.assertRaises(RuntimeError):
            store.lock("k", boom)
        self.assertEqual(store.lock("k", lambda: 1), 1)

    def test_seen(self) -> None:
        store = self.make()
        self.assertFalse(store.seen("evt_1"))
        store.mark_seen("evt_1")
        self.assertTrue(store.seen("evt_1"))
        self.assertFalse(store.seen("evt_2"))


class MemoryStoreTests(StoreContract, unittest.TestCase):
    def make(self) -> Store:
        return MemoryStore()

    def test_keeps_last_1000_events(self) -> None:
        store = MemoryStore()
        for i in range(1001):
            store.mark_seen(f"e{i}")
        self.assertFalse(store.seen("e0"))
        self.assertTrue(store.seen("e1000"))


class FileStoreTests(StoreContract, unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def make(self) -> Store:
        return FileStore(self.tmp.name)

    def test_lock_nests_different_keys(self) -> None:
        store = self.make()
        self.assertEqual(store.lock("event:1", lambda: store.lock("stock:1", lambda: 5)), 5)

    def test_failed_write_keeps_the_previous_state(self) -> None:
        store = FileStore(self.tmp.name)
        store.set("stock:1", 3)

        def crash(data: Any, handle: Any, **kwargs: Any) -> None:
            handle.write('{"values":')  # half written, then the process dies
            raise OSError("disk full")

        with mock.patch("seller360_site.store.json.dump", crash):
            with self.assertRaises(OSError):
                store.set("stock:2", 4)
        self.assertEqual(FileStore(self.tmp.name).get("stock:1"), 3)
        leftovers = [n for n in os.listdir(self.tmp.name) if n.startswith(".state-")]
        self.assertEqual(leftovers, [])

    def test_state_survives_a_new_instance(self) -> None:
        FileStore(self.tmp.name).set("last_notice", 99)
        self.assertEqual(FileStore(self.tmp.name).get("last_notice"), 99)
        self.assertTrue(os.path.exists(os.path.join(self.tmp.name, "state.json")))


class SQLiteStoreTests(StoreContract, unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def make(self) -> Store:
        return SQLiteStore(os.path.join(self.tmp.name, "state.db"))

    def test_lock_rolls_back_on_error(self) -> None:
        store = SQLiteStore(os.path.join(self.tmp.name, "rb.db"))

        def fail() -> None:
            store.set("k", 1)
            raise RuntimeError("x")

        with self.assertRaises(RuntimeError):
            store.lock("k", fail)
        self.assertIsNone(store.get("k"))
        store.close()

    def test_failed_commit_rolls_back_and_the_next_lock_works(self) -> None:
        store = SQLiteStore(os.path.join(self.tmp.name, "commit.db"))
        real = store._conn

        class FailingCommit:
            """Pass everything through, but fail the first COMMIT as a busy database would."""

            failures = 1

            def execute(self, sql: str, *args: Any) -> Any:
                if sql == "COMMIT" and self.failures:
                    self.failures -= 1
                    raise sqlite3.OperationalError("database is locked")
                return real.execute(sql, *args)

            def close(self) -> None:
                real.close()

        store._conn = FailingCommit()  # type: ignore[assignment]
        with self.assertRaises(sqlite3.OperationalError):
            store.lock("k", lambda: store.set("k", 1))
        self.assertFalse(real.in_transaction)
        self.assertIsNone(store.get("k"))
        self.assertEqual(store.lock("k", lambda: store.set("k", 2) or "ok"), "ok")
        self.assertEqual(store.get("k"), 2)
        store.close()


if __name__ == "__main__":
    unittest.main()
