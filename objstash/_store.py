"""SQLite-backed key/value storage.

A single table holds every value as a JSON payload alongside the name of the
codec used to produce it:

    CREATE TABLE stash (key TEXT PRIMARY KEY, value, codec TEXT NOT NULL)

The ``value`` column is declared without a type so it keeps SQLite's NONE
affinity; binding the JSON string stores it with TEXT storage class, which keeps
the database directly inspectable (``sqlite3 stash.db 'select * from stash'``).

Durability and concurrency: the connection runs in autocommit mode with WAL
journaling, so each write is committed immediately (no explicit save) while many
readers can run alongside a single writer. ``synchronous=NORMAL`` is durable
across process crashes; see docs/adr/ADR-0001 for the power-loss trade-off. A
reentrant process-wide lock guards the shared connection for thread safety.

The :meth:`Store.transaction` context manager opens an explicit transaction so a
batch of writes commits once, atomically. Because a transaction is global to the
shared connection, the lock is held for the batch's whole duration; other threads
block rather than having their writes swept into the batch. Transactions begin
``IMMEDIATE`` so a batch on another connection waits for the write lock instead
of failing mid-block. See ADR-0005.

Every statement goes through :meth:`Store._run`, which turns ``sqlite3.Error``
into :class:`~objstash.StorageError` so callers never see the backend's types.

Prefix queries (namespaces) use key ranges rather than ``LIKE``; see
:func:`_prefix_upper_bound` for why.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from ._exceptions import StorageError

_SCHEMA = "CREATE TABLE IF NOT EXISTS stash (key TEXT PRIMARY KEY, value, codec TEXT NOT NULL)"

#: Highest Unicode code point; it has no successor.
_MAX_CHAR = 0x10FFFF

#: UTF-16 surrogates cannot be encoded to UTF-8, so the successor search skips them.
_SURROGATES = range(0xD800, 0xE000)


def _prefix_upper_bound(prefix: str) -> str | None:
    """Return the smallest string greater than every string starting with ``prefix``.

    Prefix queries are written as ``key >= prefix AND key < bound`` rather than
    ``LIKE``: SQLite's ``LIKE`` is case-insensitive for ASCII (so ``Settings.``
    would match ``settings.theme``) and, with an ``ESCAPE`` clause, cannot use
    the primary-key index. A range compares with the BINARY collation, whose
    UTF-8 byte order matches code-point order, so it is exact and index-backed.

    Returns ``None`` when no bound exists (empty prefix, or every character is
    the maximum code point), meaning the range is open-ended.
    """
    chars = list(prefix)
    while chars:
        code = ord(chars.pop()) + 1
        if code in _SURROGATES:
            code = _SURROGATES.stop
        if code <= _MAX_CHAR:
            return "".join(chars) + chr(code)
    return None


def _prefix_clause(prefix: str) -> tuple[str, tuple[str, ...]]:
    """Build a ``WHERE`` condition and its parameters matching keys under ``prefix``.

    The condition is always one of two fixed strings and every value is a bound
    parameter, so callers may interpolate it into SQL safely (hence the
    ``nosec B608`` markers at the call sites).
    """
    bound = _prefix_upper_bound(prefix)
    if bound is None:
        return "key >= ?", (prefix,)
    return "key >= ? AND key < ?", (prefix, bound)


class Store:
    """Thread-safe key/value access to a single SQLite database."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self._lock = threading.RLock()
        self._depth = 0
        self._closed = False
        self._path = os.fspath(path)
        try:
            self._conn = sqlite3.connect(self._path, check_same_thread=False, isolation_level=None)
        except sqlite3.Error as exc:
            raise StorageError(f"cannot open stash at {self._path!r}: {exc}") from exc
        try:
            with self._lock:
                self._run("PRAGMA journal_mode=WAL")
                self._run("PRAGMA synchronous=NORMAL")
                self._run(_SCHEMA)
        except StorageError:
            self._conn.close()
            raise

    def _run(self, sql: str, params: tuple[str, ...] = ()) -> tuple[list[Any], int]:
        """Execute ``sql`` and return ``(rows, rowcount)``; the caller holds the lock.

        Fetching inside the same ``try`` matters: SQLite can report errors
        (e.g. a busy database) while stepping through rows, not only on execute.
        """
        if self._closed:
            raise StorageError(f"stash at {self._path!r} is closed")
        try:
            cursor = self._conn.execute(sql, params)
            return cursor.fetchall(), cursor.rowcount
        except sqlite3.Error as exc:
            raise StorageError(f"database error in stash at {self._path!r}: {exc}") from exc

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Run the block inside a single transaction, committing once at the end.

        Reentrant: nested calls join the outer transaction and only the
        outermost commits. Any exception rolls the whole transaction back. The
        connection lock is held for the duration, so concurrent writers wait, and
        the database write lock is taken on entry, so reads inside the block see
        a state no other connection can change before it commits.
        """
        with self._lock:
            if self._depth == 0:
                # IMMEDIATE takes the write lock up front. A deferred BEGIN starts
                # as a reader and fails with "database is locked" (without waiting)
                # if another connection writes before this one upgrades, which
                # breaks read-modify-write blocks such as ``stash.n += 1``.
                self._run("BEGIN IMMEDIATE")
            self._depth += 1
            try:
                yield
            except BaseException:
                self._depth -= 1
                if self._depth == 0:
                    self._run("ROLLBACK")
                raise
            else:
                self._depth -= 1
                if self._depth == 0:
                    self._run("COMMIT")

    def get(self, key: str) -> tuple[str, str] | None:
        """Return ``(codec, payload)`` for ``key`` or ``None`` if absent."""
        with self._lock:
            rows, _ = self._run("SELECT codec, value FROM stash WHERE key = ?", (key,))
        if not rows:
            return None
        return (rows[0][0], rows[0][1])

    def put(self, key: str, codec: str, payload: str) -> None:
        """Insert or replace the value stored under ``key``."""
        with self._lock:
            self._run(
                "INSERT INTO stash (key, value, codec) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, codec = excluded.codec",
                (key, payload, codec),
            )

    def delete(self, key: str) -> bool:
        """Delete ``key``; return ``True`` if a row was removed."""
        with self._lock:
            _, count = self._run("DELETE FROM stash WHERE key = ?", (key,))
        return count > 0

    def keys(self) -> list[str]:
        """Return all stored keys in sorted order."""
        return self.keys_with_prefix("")

    def keys_with_prefix(self, prefix: str) -> list[str]:
        """Return all keys starting with ``prefix`` (all keys if empty)."""
        where, params = _prefix_clause(prefix)
        query = f"SELECT key FROM stash WHERE {where} ORDER BY key"  # nosec B608
        with self._lock:
            rows, _ = self._run(query, params)
        return [row[0] for row in rows]

    def items_with_prefix(self, prefix: str) -> list[tuple[str, str, str]]:
        """Return ``(key, codec, payload)`` for every key starting with ``prefix``."""
        where, params = _prefix_clause(prefix)
        query = f"SELECT key, codec, value FROM stash WHERE {where} ORDER BY key"  # nosec B608
        with self._lock:
            rows, _ = self._run(query, params)
        return [(row[0], row[1], row[2]) for row in rows]

    def has_prefix(self, prefix: str) -> bool:
        """Return whether any key starts with ``prefix``."""
        where, params = _prefix_clause(prefix)
        query = f"SELECT 1 FROM stash WHERE {where} LIMIT 1"  # nosec B608
        with self._lock:
            rows, _ = self._run(query, params)
        return bool(rows)

    def delete_prefix(self, prefix: str) -> int:
        """Delete every key starting with ``prefix``; return how many were removed."""
        where, params = _prefix_clause(prefix)
        query = f"DELETE FROM stash WHERE {where}"  # nosec B608
        with self._lock:
            _, count = self._run(query, params)
        return count

    def checkpoint(self) -> None:
        """Fold the write-ahead log into the main file and truncate it.

        A no-op for databases not in WAL mode (e.g. ``:memory:``).
        """
        with self._lock:
            self._run("PRAGMA wal_checkpoint(TRUNCATE)")

    def close(self) -> None:
        """Close the underlying database connection. Closing twice is harmless."""
        with self._lock:
            self._closed = True
            self._conn.close()
