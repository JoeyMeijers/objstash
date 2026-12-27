"""Tests for batch() transactions and concurrent access (phase 4)."""

from __future__ import annotations

import asyncio
import multiprocessing
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from objstash import ConflictError, Stash, StashError, StorageError


@pytest.fixture
def stash() -> Iterator[Stash]:
    instance = Stash(":memory:")
    yield instance
    instance.close()


def test_batch_writes_are_all_applied(stash: Stash) -> None:
    with stash.batch():
        for i in range(100):
            stash[f"k{i}"] = i
    assert len(stash) == 100
    assert stash["k0"] == 0
    assert stash["k99"] == 99


def test_batch_rolls_back_on_exception(stash: Stash) -> None:
    stash.kept = "before"
    with pytest.raises(RuntimeError), stash.batch():
        stash.a = 1
        stash.b = 2
        raise RuntimeError("boom")
    assert "a" not in stash
    assert "b" not in stash
    assert stash.kept == "before"  # writes before the batch are untouched


def test_batch_read_your_writes(stash: Stash) -> None:
    with stash.batch():
        stash.x = 10
        assert stash.x == 10  # visible within the same transaction
    assert stash.x == 10


def test_nested_batches_commit_once(stash: Stash) -> None:
    with stash.batch():
        stash.a = 1
        with stash.batch():
            stash.b = 2
        stash.c = 3
    assert stash.to_dict() == {"a": 1, "b": 2, "c": 3}


def test_nested_batch_exception_rolls_back_everything(stash: Stash) -> None:
    with pytest.raises(ValueError), stash.batch():
        stash.a = 1
        with stash.batch():
            stash.b = 2
            raise ValueError("inner")
    assert "a" not in stash
    assert "b" not in stash


def test_batch_with_mutation_proxies(stash: Stash) -> None:
    stash.tags = []
    with stash.batch():
        for i in range(50):
            stash.tags.append(i)
    assert stash.tags == list(range(50))


def test_batch_not_visible_to_other_connection_until_commit(tmp_path: Path) -> None:
    db = str(tmp_path / "iso.db")
    writer = Stash(db)
    reader = Stash(db)
    try:
        writer.committed = "yes"
        assert reader.committed == "yes"

        with writer.batch():
            writer.pending = "value"
            # A separate connection must not see uncommitted writes.
            assert "pending" not in reader
        # After the batch commits it becomes visible.
        assert reader.pending == "value"
    finally:
        writer.close()
        reader.close()


def test_concurrent_writes_distinct_keys(tmp_path: Path) -> None:
    stash = Stash(str(tmp_path / "threads.db"))
    per_thread = 100

    def write(start: int) -> None:
        for i in range(start, start + per_thread):
            stash[f"k{i}"] = i

    threads = [threading.Thread(target=write, args=(n * per_thread,)) for n in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(stash) == 4 * per_thread
    stash.close()


def test_concurrent_batches_are_serialized(tmp_path: Path) -> None:
    stash = Stash(str(tmp_path / "batches.db"))
    iterations = 50

    def bump() -> None:
        for _ in range(iterations):
            with stash.batch():
                stash.counter = stash.get("counter", 0) + 1

    threads = [threading.Thread(target=bump) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    # The lock held across each batch serializes the read-modify-write, so no
    # increments are lost.
    assert stash.counter == 4 * iterations
    stash.close()


def test_concurrent_batches_across_connections(tmp_path: Path) -> None:
    # Regression: a deferred BEGIN failed with "database is locked" when another
    # connection wrote between this batch's read and its write. Each thread opens
    # its own Stash, so the in-process lock does not serialize them.
    db = str(tmp_path / "shared.db")
    with Stash(db) as setup:
        setup.counter = 0
    iterations = 50
    errors: list[BaseException] = []

    def bump() -> None:
        stash = Stash(db)
        try:
            for _ in range(iterations):
                with stash.batch():
                    stash.counter += 1
        except BaseException as exc:  # surfaced via the assertion below
            errors.append(exc)
        finally:
            stash.close()

    threads = [threading.Thread(target=bump) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    reader = Stash(db)
    assert reader.counter == 4 * iterations
    reader.close()


# -- nested batches are savepoints -------------------------------------------


def test_caught_exception_in_nested_batch_rolls_back_only_that_batch(stash: Stash) -> None:
    with stash.batch():
        stash.before = 1
        try:
            with stash.batch():
                stash.a = 1
                raise RuntimeError("inner")
        except RuntimeError:
            pass
        stash.b = 2
    assert stash.to_dict() == {"before": 1, "b": 2}


def test_uncaught_exception_in_nested_batch_rolls_back_everything(stash: Stash) -> None:
    with pytest.raises(RuntimeError), stash.batch():
        stash.a = 1
        with stash.batch():
            stash.b = 2
            raise RuntimeError("inner")
    assert stash.to_dict() == {}


def test_deferred_save_before_nested_batch_survives_its_rollback(stash: Stash) -> None:
    stash.tags = []
    with stash.batch():
        tags = stash.tags
        tags.append("outer")  # deferred
        try:
            with stash.batch():
                stash.x = 1
                raise RuntimeError("inner")
        except RuntimeError:
            pass
    assert stash.tags == ["outer"]
    assert "x" not in stash


def test_three_levels_of_nesting(stash: Stash) -> None:
    with stash.batch():
        stash.a = 1
        with stash.batch():
            stash.b = 2
            try:
                with stash.batch():
                    stash.c = 3
                    raise ValueError
            except ValueError:
                pass
            stash.d = 4
    assert stash.to_dict() == {"a": 1, "b": 2, "d": 4}


# -- failure handling -----------------------------------------------------------


def test_failed_commit_rolls_back_and_leaves_stash_usable(
    stash: Stash, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = stash._store
    real_run = store._run

    def failing_commit(sql: str, params: tuple[str, ...] = ()) -> Any:
        if sql == "COMMIT":
            raise StorageError("simulated commit failure")
        return real_run(sql, params)

    monkeypatch.setattr(store, "_run", failing_commit)
    with pytest.raises(StorageError, match="simulated"), stash.batch():
        stash.a = 1
    monkeypatch.undo()
    assert "a" not in stash
    with stash.batch():  # no "transaction within a transaction"
        stash.b = 2
    assert stash.b == 2


def test_close_inside_batch_does_not_mask_the_original_error(stash: Stash) -> None:
    with pytest.raises(RuntimeError, match="original"), stash.batch():
        stash.a = 1
        stash.close()
        raise RuntimeError("original")


def test_close_inside_batch_then_clean_exit_raises_storage_error(stash: Stash) -> None:
    with pytest.raises(StorageError, match="closed"), stash.batch():
        stash.close()


# -- asyncio -------------------------------------------------------------------------


def test_other_asyncio_task_cannot_write_into_an_open_batch(stash: Stash) -> None:
    async def scenario() -> None:
        entered = asyncio.Event()
        release = asyncio.Event()

        async def batcher() -> None:
            with stash.batch():
                stash.a = 1
                entered.set()
                await release.wait()

        async def writer() -> None:
            await entered.wait()
            try:
                with pytest.raises(StashError, match="another asyncio task"):
                    stash.b = 2
            finally:
                release.set()

        await asyncio.gather(batcher(), writer())

    asyncio.run(scenario())
    assert stash.to_dict() == {"a": 1}


def test_batch_inside_a_single_asyncio_task_works(stash: Stash) -> None:
    async def scenario() -> None:
        with stash.batch():
            stash.a = 1
            stash.tags = [1]
            stash.tags.append(2)
        stash.b = 2  # after the batch, writes are fine again

    asyncio.run(scenario())
    assert stash.to_dict() == {"a": 1, "b": 2, "tags": [1, 2]}


# -- multiple processes --------------------------------------------------------------


def _add_items(path: str, worker: int, count: int, use_batch: bool) -> None:
    stash = Stash(path, timeout=30)
    try:
        for i in range(count):
            item = f"{worker}-{i}"
            while True:
                try:
                    if use_batch:
                        with stash.batch():
                            stash.seen.add(item)
                    else:
                        stash.seen.add(item)
                    break
                except ConflictError:
                    continue  # someone else saved first: re-read and retry
    finally:
        stash.close()


@pytest.mark.parametrize("use_batch", [True, False], ids=["batch", "retry-on-conflict"])
def test_concurrent_processes_lose_no_updates(tmp_path: Path, use_batch: bool) -> None:
    path = str(tmp_path / "shared.db")
    with Stash(path) as stash:
        stash.seen = set()
    workers, count = 4, 25
    context = multiprocessing.get_context("spawn")
    processes = [
        context.Process(target=_add_items, args=(path, worker, count, use_batch))
        for worker in range(workers)
    ]
    for process in processes:
        process.start()
    for process in processes:
        process.join(timeout=120)
        assert process.exitcode == 0
    with Stash(path) as stash:
        assert len(stash.seen) == workers * count
