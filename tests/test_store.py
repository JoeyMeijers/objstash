"""Tests for the SQLite store, including thread and multi-connection access."""

from __future__ import annotations

import gc
import os
import sqlite3
import sys
import threading
import warnings
from pathlib import Path

import pytest

from objstash import Stash, StashError, StorageError
from objstash._store import Store, _close_connection, _current_task, _prefix_upper_bound


def test_put_get_delete_roundtrip() -> None:
    store = Store(":memory:")
    assert store.get("k") is None
    store.put("k", "json", '"v"')
    assert store.get("k") == ("json", '"v"')
    assert store.delete("k") is True
    assert store.delete("k") is False
    assert store.get("k") is None
    store.close()


def test_put_replaces_existing() -> None:
    store = Store(":memory:")
    store.put("k", "json", "1")
    store.put("k", "json", "2")
    assert store.get("k") == ("json", "2")
    store.close()


def test_keys_sorted() -> None:
    store = Store(":memory:")
    store.put("c", "json", "1")
    store.put("a", "json", "1")
    store.put("b", "json", "1")
    assert store.keys() == ["a", "b", "c"]
    store.close()


def test_second_connection_sees_writes(tmp_path: Path) -> None:
    # Read-through across separate connections (simulates two processes).
    db = str(tmp_path / "shared.db")
    writer = Store(db)
    writer.put("k", "json", '"hello"')

    reader = Store(db)
    assert reader.get("k") == ("json", '"hello"')

    writer.put("k", "json", '"updated"')
    assert reader.get("k") == ("json", '"updated"')  # last-write-wins, no stale cache

    writer.close()
    reader.close()


def test_concurrent_writes_from_threads(tmp_path: Path) -> None:
    stash = Stash(str(tmp_path / "threads.db"))
    key_count = 100

    def write(start: int) -> None:
        for i in range(start, start + key_count):
            stash[f"k{i}"] = i

    threads = [threading.Thread(target=write, args=(n * key_count,)) for n in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(stash.keys()) == 4 * key_count
    assert stash["k0"] == 0
    assert stash[f"k{4 * key_count - 1}"] == 4 * key_count - 1
    stash.close()


@pytest.mark.parametrize(
    ("prefix", "bound"),
    [
        ("", None),
        ("a.", "a/"),
        ("settings.", "settings/"),
        ("a\ud7ff", "a\ue000"),  # skips the UTF-16 surrogate block
        ("a\U0010ffff", "b"),  # max code point carries into the previous char
        ("\U0010ffff", None),
    ],
)
def test_prefix_upper_bound(prefix: str, bound: str | None) -> None:
    assert _prefix_upper_bound(prefix) == bound


def test_prefix_queries_match_exact_case_and_boundaries() -> None:
    store = Store(":memory:")
    for key in ["a.x", "a.y", "A.x", "a/z", "a", "ab.x"]:
        store.put(key, "json", "1")
    assert store.keys_with_prefix("a.") == ["a.x", "a.y"]
    assert store.has_prefix("A.") is True
    assert store.has_prefix("b.") is False
    assert store.delete_prefix("a.") == 2
    assert store.keys() == ["A.x", "a", "a/z", "ab.x"]
    store.close()


def test_prefix_on_max_code_point_is_open_ended() -> None:
    store = Store(":memory:")
    store.put("\U0010ffff.x", "json", "1")
    assert store.keys_with_prefix("\U0010ffff") == ["\U0010ffff.x"]
    store.close()


def test_prefix_query_uses_primary_key_index() -> None:
    store = Store(":memory:")
    plan = store._conn.execute(
        "EXPLAIN QUERY PLAN SELECT key FROM stash WHERE key >= ? AND key < ?",
        ("a.", "a/"),
    ).fetchall()
    assert any("SEARCH" in str(row[-1]) for row in plan)
    store.close()


# -- error translation ---------------------------------------------------------


def test_open_in_missing_directory_raises_storage_error(tmp_path: Path) -> None:
    target = tmp_path / "no-such-dir" / "app.db"
    with pytest.raises(StorageError, match="cannot open stash") as info:
        Stash(target)
    assert repr(str(target)) in str(info.value)  # the message quotes the path with !r
    assert isinstance(info.value.__cause__, sqlite3.Error)


def test_open_non_database_file_raises_storage_error(tmp_path: Path) -> None:
    target = tmp_path / "not-a-db.db"
    target.write_bytes(b"this is plainly not an SQLite database file" * 10)
    with pytest.raises(StorageError, match="not a database"):
        Stash(target)


def test_accepts_pathlike(tmp_path: Path) -> None:
    with Stash(tmp_path / "pathlike.db") as stash:
        stash.x = 1
    with Stash(tmp_path / "pathlike.db") as stash:
        assert stash.x == 1


def test_use_after_close_raises_storage_error() -> None:
    stash = Stash(":memory:")
    stash.close()
    stash.close()  # closing twice is harmless
    with pytest.raises(StorageError, match="is closed"):
        stash.x = 1
    with pytest.raises(StorageError, match="is closed"):
        stash.keys()


def test_database_errors_are_wrapped() -> None:
    store = Store(":memory:")
    store._conn.execute("DROP TABLE stash")
    with pytest.raises(StorageError, match="no such table") as info:
        store.get("k")
    assert isinstance(info.value.__cause__, sqlite3.OperationalError)
    store.close()


def test_storage_error_is_a_stash_error() -> None:
    assert issubclass(StorageError, StashError)


# -- connection options and guards ---------------------------------------------


def test_timeout_is_passed_to_sqlite(tmp_path: Path) -> None:
    path = tmp_path / "s.db"
    holder = sqlite3.connect(path, isolation_level=None)
    Stash(path).close()  # create the schema first
    holder.execute("BEGIN IMMEDIATE")
    try:
        stash = Stash(path, timeout=0)
        with pytest.raises(StorageError, match="locked"):
            stash.x = 1
        stash.close()
    finally:
        holder.execute("ROLLBACK")
        holder.close()


@pytest.mark.parametrize(
    ("timeout", "error"),
    [(-1, ValueError), (float("nan"), ValueError), ("5", TypeError), (True, TypeError)],
)
def test_invalid_timeout_is_rejected(timeout: object, error: type[Exception]) -> None:
    with pytest.raises(error):
        Stash(":memory:", timeout=timeout)  # type: ignore[arg-type]


def test_use_after_fork_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    stash = Stash(":memory:")
    stash.x = 1
    real_pid = os.getpid()
    monkeypatch.setattr(os, "getpid", lambda: real_pid + 1)
    with pytest.raises(StorageError, match="another process"):
        _ = stash.x
    monkeypatch.undo()
    assert stash.x == 1
    stash.close()


def test_finalizer_does_not_close_a_parents_connection_after_fork() -> None:
    conn = sqlite3.connect(":memory:")
    _close_connection(conn, os.getpid() + 1)  # "another process" opened it
    conn.execute("SELECT 1")  # still open
    _close_connection(conn, os.getpid())
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")


def test_unclosed_stash_emits_no_resource_warning(tmp_path: Path) -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error", ResourceWarning)
        stash = Stash(tmp_path / "s.db")
        stash.x = 1
        del stash
        gc.collect()


def test_lone_surrogate_raises_stash_error() -> None:
    stash = Stash(":memory:")
    with pytest.raises(StashError, match="surrogate"):
        stash.x = "\ud800"
    with pytest.raises(StashError, match="surrogate"):
        stash["\ud800"] = 1
    assert stash.to_dict() == {}
    stash.close()


def test_replace_is_a_compare_and_swap() -> None:
    store = Store(":memory:")
    store.put("k", "json", "1")
    assert store.replace("k", ("json", "2"), ("json", "3")) is False
    assert store.get("k") == ("json", "1")
    assert store.replace("k", ("json", "1"), ("json", "3")) is True
    assert store.get("k") == ("json", "3")
    assert store.replace("missing", ("json", "1"), ("json", "2")) is False
    assert store.get("missing") is None
    store.close()


def test_defer_outside_a_transaction_returns_false() -> None:
    class Entry:
        key = "k"

        def expected_row(self) -> tuple[str, str]:
            raise AssertionError("not deferred")

        def flush(self) -> None:
            raise AssertionError("not deferred")

        def abandon(self) -> None:
            raise AssertionError("not deferred")

    store = Store(":memory:")
    assert store.defer(Entry()) is False
    store.close()


def test_current_task_without_asyncio_imported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(sys.modules, "asyncio", raising=False)
    assert _current_task() is None
