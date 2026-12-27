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
of failing mid-block, and nested transactions are savepoints, so a failed inner
block rolls back on its own. See ADR-0005.

Inside a transaction, mutation proxies *defer* their saves (:meth:`Store.defer`):
the value is encoded once, when its key is next touched or the transaction ends,
instead of once per mutation. See ADR-0004.

Every statement goes through :meth:`Store._run`, which turns ``sqlite3.Error``
into :class:`~objstash.StorageError` so callers never see the backend's types.

Prefix queries (namespaces) use key ranges rather than ``LIKE``; see
:func:`_prefix_upper_bound` for why.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import threading
import weakref
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, Protocol

from ._exceptions import StashError, StorageError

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


class Deferred(Protocol):
    """A pending save registered with :meth:`Store.defer` (a proxy's binding)."""

    key: str

    def expected_row(self) -> tuple[str, str]:
        """The ``(codec, payload)`` row the entry's snapshot was read from."""

    def flush(self) -> None:
        """Write the pending value now."""

    def abandon(self) -> None:
        """Drop the pending value; its transaction was rolled back."""


#: Deferred entries indexed by key, then by ``id(entry)``, so per-key checks and
#: flushes do not scan every entry of a batch.
_ByKey = dict[str, dict[int, Deferred]]


def _current_task() -> object | None:
    """Return the running asyncio task, or ``None`` outside one.

    Looked up through ``sys.modules`` so that a program which never imports
    asyncio does not pay for importing it here.
    """
    asyncio = sys.modules.get("asyncio")
    if asyncio is None:
        return None
    try:
        task: object | None = asyncio.current_task()
    except RuntimeError:  # no running event loop in this thread
        return None
    return task


def _close_connection(conn: sqlite3.Connection, pid: int) -> None:
    """Finalizer: close ``conn`` if it belongs to this process.

    A forked child inherits the parent's connection object; closing it there
    could disturb the parent's locks, so only the opening process closes it.
    """
    if os.getpid() == pid:
        conn.close()


def _check_timeout(timeout: float) -> float:
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise TypeError(f"timeout must be a number of seconds, not {type(timeout).__name__}")
    if not timeout >= 0:  # also rejects NaN
        raise ValueError(f"timeout must be >= 0 seconds, got {timeout!r}")
    return float(timeout)


class Store:
    """Thread-safe key/value access to a single SQLite database."""

    def __init__(self, path: str | os.PathLike[str], timeout: float = 5.0) -> None:
        self._lock = threading.RLock()
        self._depth = 0
        self._task: object | None = None
        self._pending: _ByKey = {}
        #: Entries written in each open transaction level (outermost first), so
        #: a rollback can mark them stale too, not only the still-pending ones.
        self._written: list[_ByKey] = []
        self._closed = False
        self._pid = os.getpid()
        self._path = os.fspath(path)
        try:
            self._conn = sqlite3.connect(
                self._path,
                timeout=_check_timeout(timeout),
                check_same_thread=False,
                isolation_level=None,
            )
        except sqlite3.Error as exc:
            raise StorageError(f"cannot open stash at {self._path!r}: {exc}") from exc
        # Closes the connection when the Store is garbage collected, so a
        # stash that is never closed does not emit ``ResourceWarning``.
        self._finalizer = weakref.finalize(self, _close_connection, self._conn, self._pid)
        try:
            with self._lock:
                self._run("PRAGMA journal_mode=WAL")
                self._run("PRAGMA synchronous=NORMAL")
                self._run(_SCHEMA)
        except StorageError:
            self._finalizer()
            raise

    def _check_access(self) -> None:
        """Refuse use from a closed store, a forked child, or a foreign asyncio task."""
        if self._closed:
            raise StorageError(f"stash at {self._path!r} is closed")
        if os.getpid() != self._pid:
            # SQLite forbids carrying a connection across fork(); using it in
            # the child can corrupt the database.
            raise StorageError(
                f"stash at {self._path!r} was opened in another process; "
                "open a new Stash in this process (after fork)"
            )
        if self._depth and self._task is not None and _current_task() is not self._task:
            # The RLock is reentrant on the event-loop thread, so without this
            # another task's writes would silently join (and roll back with)
            # the open batch.
            raise StashError(
                "stash.batch() is open in another asyncio task; do not await inside batch()"
            )

    def _run(self, sql: str, params: tuple[str, ...] = ()) -> tuple[list[Any], int]:
        """Execute ``sql`` and return ``(rows, rowcount)``; the caller holds the lock.

        Fetching inside the same ``try`` matters: SQLite can report errors
        (e.g. a busy database) while stepping through rows, not only on execute.
        """
        self._check_access()
        try:
            cursor = self._conn.execute(sql, params)
            return cursor.fetchall(), cursor.rowcount
        except sqlite3.Error as exc:
            raise StorageError(f"database error in stash at {self._path!r}: {exc}") from exc
        except UnicodeEncodeError as exc:
            raise StashError(
                f"text contains a character that cannot be stored (a lone surrogate?): {exc}"
            ) from exc

    # -- deferred proxy saves ----------------------------------------------

    def defer(self, entry: Deferred) -> bool:
        """Queue ``entry`` to be flushed later if a transaction is open.

        Returns ``False`` (and queues nothing) outside a transaction, where the
        caller should write immediately. Queuing the same entry twice is a
        no-op, which is what turns N mutations into one encode.

        Returns ``False`` too, so that the caller writes now and any conflict is
        raised at the mutation that causes it rather than at a later, unrelated
        statement or at commit, when:

        * another entry for the same key has already saved or queued a save in
          this transaction (two reads of one key, both mutated); the others are
          flushed first;
        * the entry is not yet queued and its key no longer holds the row it
          was read from (reassigned or deleted since, by anyone). Checked once
          per queuing, not per mutation, so a hot loop still costs one encode.
        """
        with self._lock:
            self._check_access()
            if not self._depth:
                return False
            token = id(entry)
            key = entry.key
            if token in self._pending.get(key, {}):
                return True
            if self._has_other_writer(token, key):
                self._flush_key(key)
                return False
            rows, _ = self._run("SELECT codec, value FROM stash WHERE key = ?", (key,))
            if not rows or (rows[0][0], rows[0][1]) != entry.expected_row():
                return False
            self._pending.setdefault(key, {})[token] = entry
            return True

    def _has_other_writer(self, token: int, key: str) -> bool:
        """Whether an entry other than ``token`` saved or queued ``key`` in this transaction."""
        for level in (self._pending, *self._written):
            bucket = level.get(key)
            if bucket and (len(bucket) > 1 or token not in bucket):
                return True
        return False

    def written(self, entry: Deferred) -> None:
        """Record that ``entry`` wrote inside the open transaction, if any.

        If that transaction level rolls back, ``entry`` is abandoned: its idea
        of the stored row is no longer true.
        """
        with self._lock:
            if self._written:
                self._written[-1].setdefault(entry.key, {}).setdefault(id(entry), entry)

    def _flush_key(self, key: str) -> None:
        """Flush the pending entries for ``key``; the caller holds the lock."""
        bucket = self._pending.get(key)
        if not bucket:
            return
        self._check_access()  # before popping anything, so a refused caller drops nothing
        while bucket:
            # Popped before flushing: the flush writes through this store and
            # must not find itself still pending.
            token = next(iter(bucket))
            entry = bucket.pop(token)
            try:
                entry.flush()
            except BaseException:
                # Its change is now in neither the queue nor the database;
                # make the next save say so instead of losing it silently.
                entry.abandon()
                raise
            finally:
                if not bucket and self._pending.get(key) is bucket:
                    del self._pending[key]

    def _flush_prefix(self, prefix: str) -> None:
        for key in [key for key in self._pending if key.startswith(prefix)]:
            self._flush_key(key)

    def _flush_all(self) -> None:
        for key in list(self._pending):
            self._flush_key(key)

    def _abandon_pending(self, written: _ByKey | None = None) -> None:
        pending, self._pending = self._pending, {}
        self._abandon({**(written or {}), **pending})

    @staticmethod
    def _abandon(levels: _ByKey) -> None:
        for bucket in levels.values():
            for entry in bucket.values():
                entry.abandon()

    # -- transactions ------------------------------------------------------

    @contextmanager
    def atomic(self) -> Iterator[None]:
        """Make a few internal statements all-or-nothing, as cheaply as possible.

        Outside a transaction this is :meth:`transaction`. Inside one it is a
        bare savepoint: no user code runs inside it, so deferred saves need not
        be flushed first, and a rollback abandons only the entries it wrote.
        Used for multi-statement assignments and deletes, which would otherwise
        flush every pending proxy on each ``stash.x = ...`` inside a batch.
        """
        with self.transaction(internal=True):
            yield

    @contextmanager
    def transaction(self, *, internal: bool = False) -> Iterator[None]:
        """Run the block inside a single transaction, committing once at the end.

        Reentrant: a nested call opens a savepoint, so an exception inside it
        rolls back only the nested block (and propagates as usual); only the
        outermost call commits. The connection lock is held for the duration,
        so concurrent writers wait, and the database write lock is taken on
        entry, so reads inside the block see a state no other connection can
        change before it commits.
        """
        with self._lock:
            depth = self._depth
            savepoint = f"objstash_{depth}"
            if depth == 0:
                # IMMEDIATE takes the write lock up front. A deferred BEGIN starts
                # as a reader and fails with "database is locked" (without waiting)
                # if another connection writes before this one upgrades, which
                # breaks read-modify-write blocks such as ``stash.n += 1``.
                self._run("BEGIN IMMEDIATE")
                self._task = _current_task()
                self._written = []
            else:
                if not internal:
                    # Saves deferred before a user savepoint belong to the outer
                    # block; write them now so rolling it back cannot undo them.
                    self._flush_all()
                self._run(f"SAVEPOINT {savepoint}")
            self._depth = depth + 1
            self._written.append({})
            try:
                yield
            except BaseException:
                self._finish(depth, savepoint, success=False, internal=internal)
                raise
            else:
                self._finish(depth, savepoint, success=True, internal=internal)

    def _finish(self, depth: int, savepoint: str, *, success: bool, internal: bool) -> None:
        """Commit (or release) the transaction level ``depth``, or roll it back."""
        try:
            if success:
                try:
                    if depth == 0:
                        self._flush_all()
                        self._run("COMMIT")
                    else:
                        # Pending saves stay queued: the enclosing level owns them.
                        self._run(f"RELEASE {savepoint}")
                except BaseException:
                    # A failed flush or COMMIT must not leave the transaction
                    # open: the next BEGIN would fail on it.
                    self._rollback(depth, savepoint, internal=internal)
                    raise
                level = self._written.pop()
                if self._written:  # released into the enclosing level
                    for key, bucket in level.items():
                        self._written[-1].setdefault(key, {}).update(bucket)
                return
            self._rollback(depth, savepoint, internal=internal)
        finally:
            self._depth = depth
            if depth == 0:
                self._task = None
                self._written = []

    def _rollback(self, depth: int, savepoint: str, *, internal: bool) -> None:
        written = self._written.pop() if self._written else {}
        if internal and depth:
            # Nothing was queued inside an internal savepoint; only entries it
            # wrote are affected by rolling it back.
            self._abandon(written)
        else:
            self._abandon_pending(written)
        if self._closed:
            # Closing the connection already discarded the transaction; a
            # ROLLBACK here would only mask the caller's original exception.
            return
        if depth == 0:
            self._run("ROLLBACK")
        else:
            self._run(f"ROLLBACK TO {savepoint}")
            self._run(f"RELEASE {savepoint}")

    # -- key/value operations ----------------------------------------------

    def get(self, key: str) -> tuple[str, str] | None:
        """Return ``(codec, payload)`` for ``key`` or ``None`` if absent."""
        with self._lock:
            self._flush_key(key)
            rows, _ = self._run("SELECT codec, value FROM stash WHERE key = ?", (key,))
        if not rows:
            return None
        return (rows[0][0], rows[0][1])

    def put(self, key: str, codec: str, payload: str) -> None:
        """Insert or replace the value stored under ``key``."""
        with self._lock:
            self._flush_key(key)
            self._run(
                "INSERT INTO stash (key, value, codec) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, codec = excluded.codec",
                (key, payload, codec),
            )

    def replace(self, key: str, expected: tuple[str, str], new: tuple[str, str]) -> bool:
        """Overwrite ``key`` only if it still holds ``expected`` (``(codec, payload)``).

        Returns ``False`` without writing when the row is gone or different.
        This compare-and-swap is a single statement, so it is atomic across
        connections even in autocommit mode.
        """
        with self._lock:
            self._flush_key(key)
            _, count = self._run(
                "UPDATE stash SET codec = ?, value = ? WHERE key = ? AND codec = ? AND value = ?",
                (new[0], new[1], key, expected[0], expected[1]),
            )
        return count > 0

    def delete(self, key: str) -> bool:
        """Delete ``key``; return ``True`` if a row was removed."""
        with self._lock:
            self._flush_key(key)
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
            self._flush_prefix(prefix)
            rows, _ = self._run(query, params)
        return [row[0] for row in rows]

    def items_with_prefix(self, prefix: str) -> list[tuple[str, str, str]]:
        """Return ``(key, codec, payload)`` for every key starting with ``prefix``."""
        where, params = _prefix_clause(prefix)
        query = f"SELECT key, codec, value FROM stash WHERE {where} ORDER BY key"  # nosec B608
        with self._lock:
            self._flush_prefix(prefix)
            rows, _ = self._run(query, params)
        return [(row[0], row[1], row[2]) for row in rows]

    def has_prefix(self, prefix: str) -> bool:
        """Return whether any key starts with ``prefix``."""
        where, params = _prefix_clause(prefix)
        query = f"SELECT 1 FROM stash WHERE {where} LIMIT 1"  # nosec B608
        with self._lock:
            self._flush_prefix(prefix)
            rows, _ = self._run(query, params)
        return bool(rows)

    def delete_prefix(self, prefix: str) -> int:
        """Delete every key starting with ``prefix``; return how many were removed."""
        where, params = _prefix_clause(prefix)
        query = f"DELETE FROM stash WHERE {where}"  # nosec B608
        with self._lock:
            self._flush_prefix(prefix)
            _, count = self._run(query, params)
        return count

    def checkpoint(self) -> None:
        """Fold the write-ahead log into the main file and truncate it.

        A no-op for databases not in WAL mode (e.g. ``:memory:``).
        """
        with self._lock:
            self._run("PRAGMA wal_checkpoint(TRUNCATE)")

    def close(self) -> None:
        """Close the underlying database connection. Closing twice is harmless.

        Saves still deferred by an open transaction are discarded with it.
        """
        with self._lock:
            self._abandon_pending()
            self._closed = True
            self._finalizer()
