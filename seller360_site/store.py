"""State the site keeps for the integration helper (SPEC §6).

A store holds integers by key (``stock:<row>``, ``price:<row>``,
``last_notice``), gives a cross-process lock and remembers webhook event ids.

* :class:`Store` - the base class to subclass for your own database.
* :class:`MemoryStore` - one process only (tests, scripts).
* :class:`FileStore` - a JSON file and ``fcntl.flock`` lock files (Unix).
* :class:`SQLiteStore` - an SQLite file; ``BEGIN IMMEDIATE`` is the lock.
"""

from __future__ import annotations

import abc
import hashlib
import json
import os
import sqlite3
import tempfile
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterator, Optional, TypeVar

T = TypeVar("T")

EVENT_TTL = 7 * 24 * 3600  # keep seen event ids for 7 days
EVENT_CAP = 1000  # or the last 1000 where a store cannot expire


class Store(abc.ABC):
    """The store interface used by :class:`seller360_site.Site`.

    Subclasses implement :meth:`get`, :meth:`set` and :meth:`lock`. The
    default :meth:`seen` / :meth:`mark_seen` keep ``event:<id>`` keys with the
    unix time as the value; override them to expire old ids.
    """

    @abc.abstractmethod
    def get(self, key: str) -> Optional[int]:
        """Return the integer stored under ``key``, or ``None``."""

    @abc.abstractmethod
    def set(self, key: str, value: int) -> None:
        """Store the integer ``value`` under ``key``."""

    @abc.abstractmethod
    def lock(self, key: str, fn: Callable[[], T]) -> T:
        """Run ``fn`` while holding an exclusive lock on ``key`` across processes; return its result.

        A different key must be lockable inside ``fn``: the webhook lock
        ``event:<id>`` holds ``stock:<row>``, ``price:<row>`` or ``command:<id>``.
        """

    def seen(self, event_id: str) -> bool:
        """Return whether the webhook event ``event_id`` was already handled."""
        return self.get("event:" + event_id) is not None

    def mark_seen(self, event_id: str) -> None:
        """Remember that the webhook event ``event_id`` was handled."""
        self.set("event:" + event_id, int(time.time()))


class MemoryStore(Store):
    """An in-memory store for one process (tests and short scripts)."""

    def __init__(self) -> None:
        self.values: Dict[str, int] = {}
        self._events: "OrderedDict[str, int]" = OrderedDict()
        self._lock = threading.RLock()

    def get(self, key: str) -> Optional[int]:
        """Return the integer stored under ``key``, or ``None``."""
        with self._lock:
            return self.values.get(key)

    def set(self, key: str, value: int) -> None:
        """Store the integer ``value`` under ``key``."""
        with self._lock:
            self.values[key] = int(value)

    def lock(self, key: str, fn: Callable[[], T]) -> T:
        """Run ``fn`` under a process-wide re-entrant lock."""
        with self._lock:
            return fn()

    def seen(self, event_id: str) -> bool:
        """Return whether the event id is among the last 1000 handled."""
        with self._lock:
            return event_id in self._events

    def mark_seen(self, event_id: str) -> None:
        """Remember the event id, keeping the last 1000."""
        with self._lock:
            self._events[event_id] = int(time.time())
            self._events.move_to_end(event_id)
            while len(self._events) > EVENT_CAP:
                self._events.popitem(last=False)


class FileStore(Store):
    """A store in one JSON file under ``directory``, locked with ``fcntl.flock`` (Unix only).

    ``state.json`` holds the values and seen event ids (7 days, at most 1000);
    ``state.lock`` guards it, and ``locks/<hash>.lock`` is one lock file per
    :meth:`lock` key.
    """

    def __init__(self, directory: str) -> None:
        import fcntl  # noqa: F401  (fail early on platforms without it)

        self.directory = directory
        os.makedirs(os.path.join(directory, "locks"), exist_ok=True)
        self._path = os.path.join(directory, "state.json")
        self._data_lock = os.path.join(directory, "state.lock")
        self._held = threading.local()

    @contextmanager
    def _flock(self, path: str) -> Iterator[None]:
        """Hold an exclusive ``flock`` on ``path`` for the duration of the block."""
        import fcntl

        with open(path, "a+") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _read(self) -> Dict[str, Any]:
        """Read the JSON state (empty when missing or unreadable)."""
        try:
            with open(self._path, encoding="utf-8") as handle:
                loaded = json.load(handle)
        except (OSError, ValueError):
            loaded = None
        data: Dict[str, Any] = loaded if isinstance(loaded, dict) else {}
        data.setdefault("values", {})
        data.setdefault("events", {})
        return data

    def _write(self, data: Dict[str, Any]) -> None:
        """Write the JSON state atomically (temporary file + rename)."""
        fd, tmp = tempfile.mkstemp(dir=self.directory, prefix=".state-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, separators=(",", ":"))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self._path)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise

    def get(self, key: str) -> Optional[int]:
        """Return the integer stored under ``key``, or ``None``."""
        with self._flock(self._data_lock):
            value = self._read()["values"].get(key)
        return None if value is None else int(value)

    def set(self, key: str, value: int) -> None:
        """Store the integer ``value`` under ``key``."""
        with self._flock(self._data_lock):
            data = self._read()
            data["values"][key] = int(value)
            self._write(data)

    def lock(self, key: str, fn: Callable[[], T]) -> T:
        """Run ``fn`` holding ``locks/<sha256(key)>.lock``; re-entrant within a thread."""
        held = getattr(self._held, "keys", None)
        if held is None:
            held = self._held.keys = set()
        if key in held:
            return fn()
        name = hashlib.sha256(key.encode("utf-8")).hexdigest() + ".lock"
        with self._flock(os.path.join(self.directory, "locks", name)):
            held.add(key)
            try:
                return fn()
            finally:
                held.discard(key)

    def seen(self, event_id: str) -> bool:
        """Return whether the event id was handled in the last 7 days."""
        with self._flock(self._data_lock):
            stamp = self._read()["events"].get(event_id)
        return stamp is not None and int(stamp) > time.time() - EVENT_TTL

    def mark_seen(self, event_id: str) -> None:
        """Remember the event id; drop ids older than 7 days and keep at most 1000."""
        now = int(time.time())
        with self._flock(self._data_lock):
            data = self._read()
            events = {k: int(v) for k, v in data["events"].items() if int(v) > now - EVENT_TTL}
            events[event_id] = now
            if len(events) > EVENT_CAP:
                newest = sorted(events.items(), key=lambda kv: kv[1])[-EVENT_CAP:]
                events = dict(newest)
            data["events"] = events
            self._write(data)


class SQLiteStore(Store):
    """A store in an SQLite file (table ``s360_state``); :meth:`lock` is ``BEGIN IMMEDIATE``.

    The lock is database-wide, so keep the locked work short. Seen event ids
    are kept for 7 days.
    """

    def __init__(self, path: str, table: str = "s360_state", timeout: float = 30.0) -> None:
        if not table.replace("_", "").isalnum():
            raise ValueError("table name must be letters, digits and underscores")
        self.path = path
        self.table = table
        self._conn = sqlite3.connect(path, timeout=timeout, isolation_level=None, check_same_thread=False)
        self._mutex = threading.RLock()
        self._depth = 0
        with self._mutex:
            self._conn.execute(
                f"CREATE TABLE IF NOT EXISTS {table} (k TEXT PRIMARY KEY, v INTEGER NOT NULL)"  # noqa: S608
            )

    def close(self) -> None:
        """Close the database connection."""
        self._conn.close()

    def get(self, key: str) -> Optional[int]:
        """Return the integer stored under ``key``, or ``None``."""
        with self._mutex:
            row = self._conn.execute(f"SELECT v FROM {self.table} WHERE k = ?", (key,)).fetchone()  # noqa: S608
        return None if row is None else int(row[0])

    def set(self, key: str, value: int) -> None:
        """Store the integer ``value`` under ``key``."""
        with self._mutex:
            self._conn.execute(
                f"INSERT OR REPLACE INTO {self.table} (k, v) VALUES (?, ?)",  # noqa: S608
                (key, int(value)),
            )

    def lock(self, key: str, fn: Callable[[], T]) -> T:
        """Run ``fn`` inside ``BEGIN IMMEDIATE`` ... ``COMMIT``.

        The lock is database-wide, so a nested ``lock`` (any key) runs inside
        the same transaction. If ``fn`` or the ``COMMIT`` fails (for example
        ``database is locked``), the transaction is rolled back before the
        error is raised, so the connection is never left inside an open
        transaction and the next :meth:`lock` works.
        """
        with self._mutex:
            if self._depth:
                self._depth += 1
                try:
                    return fn()
                finally:
                    self._depth -= 1
            self._conn.execute("BEGIN IMMEDIATE")
            self._depth = 1
            try:
                result = fn()
                self._conn.execute("COMMIT")
            except BaseException:
                try:
                    self._conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass  # no transaction left to roll back; the first error matters
                raise
            finally:
                self._depth = 0
            return result

    def seen(self, event_id: str) -> bool:
        """Return whether the event id was handled in the last 7 days."""
        stamp = self.get("event:" + event_id)
        return stamp is not None and stamp > time.time() - EVENT_TTL

    def mark_seen(self, event_id: str) -> None:
        """Remember the event id and delete ids older than 7 days."""
        now = int(time.time())
        with self._mutex:
            self._conn.execute(
                f"DELETE FROM {self.table} WHERE k LIKE 'event:%' AND v < ?",  # noqa: S608
                (now - EVENT_TTL,),
            )
        self.set("event:" + event_id, now)
