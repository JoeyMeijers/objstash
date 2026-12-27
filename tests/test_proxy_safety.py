"""Regression tests for proxy write-back safety (ADR-0004, 0.5.0).

Covers stale snapshots (compare-and-swap saves), detaching values that enter a
proxy, failed saves, and containers handed out by proxies.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Iterator
from typing import Any

import pytest

from objstash import ConflictError, Stash, StashError, StorageError, UnsupportedTypeError
from objstash._codecs import encode


@pytest.fixture
def stash() -> Iterator[Stash]:
    instance = Stash(":memory:")
    yield instance
    instance.close()


def _writes(stash: Stash) -> list[str]:
    statements: list[str] = []
    stash._store._conn.set_trace_callback(statements.append)
    return statements


def _count_writes(statements: list[str]) -> int:
    return sum(sql.startswith(("INSERT", "UPDATE", "DELETE")) for sql in statements)


# -- stale proxies never resurrect or corrupt keys ---------------------------


def test_proxy_of_deleted_key_raises_and_does_not_resurrect(stash: Stash) -> None:
    stash.tags = [1]
    tags = stash.tags
    del stash.tags
    with pytest.raises(ConflictError, match="deleted, replaced, or changed"):
        tags.append(2)
    assert "tags" not in stash


def test_proxy_of_key_turned_into_namespace_raises(stash: Stash) -> None:
    stash.a = [1]
    a = stash.a
    stash["a.b"] = 1  # replaces the value at "a" with a namespace
    with pytest.raises(ConflictError):
        a.append(2)
    assert stash.to_dict() == {"a": {"b": 1}}


def test_proxy_of_cleared_stash_raises(stash: Stash) -> None:
    stash.cfg = {"x": 1}
    cfg = stash.cfg
    stash.clear()
    with pytest.raises(ConflictError):
        cfg["y"] = 2
    assert stash.to_dict() == {}


def test_two_aliases_from_separate_reads_conflict(stash: Stash) -> None:
    stash.tags = []
    first = stash.tags
    second = stash.tags
    first.append(1)
    with pytest.raises(ConflictError):
        second.append(2)
    assert stash.tags == [1]


def test_aliases_from_one_read_share_state(stash: Stash) -> None:
    stash.cfg = {"users": []}
    cfg = stash.cfg
    users = cfg["users"]
    users.append("a")
    cfg["x"] = 1  # same binding: knows about the previous save
    assert stash.cfg == {"users": ["a"], "x": 1}


def test_conflict_is_detected_across_connections(tmp_path: Any) -> None:
    path = tmp_path / "s.db"
    one, two = Stash(path), Stash(path)
    try:
        one.seen = set()
        snapshot = one.seen
        two.seen.add("other")
        with pytest.raises(ConflictError):
            snapshot.add("mine")
        assert one.seen == {"other"}
    finally:
        one.close()
        two.close()


def test_rereading_after_conflict_works(stash: Stash) -> None:
    stash.tags = ["a"]
    stale = stash.tags
    stash.tags = ["b"]
    with pytest.raises(ConflictError):
        stale.append("c")
    stash.tags.append("c")
    assert stash.tags == ["b", "c"]


def test_conflict_error_is_a_stash_error() -> None:
    assert issubclass(ConflictError, StashError)


def test_noop_mutation_does_not_write(stash: Stash) -> None:
    stash.seen = {1}
    stash.cfg = {"a": 1}
    seen, cfg = stash.seen, stash.cfg
    statements = _writes(stash)
    seen.discard(99)
    cfg.pop("missing", None)
    cfg.update({"a": 1})
    assert _count_writes(statements) == 0
    assert stash.seen == {1}


def test_noop_mutation_of_deleted_key_does_not_raise(stash: Stash) -> None:
    # Nothing changed, so there is nothing to save and no conflict to report.
    stash.seen = {1}
    seen = stash.seen
    del stash.seen
    seen.discard(99)
    assert "seen" not in stash


# -- values entering a proxy are detached and validated -----------------------


def test_extend_with_another_keys_items_does_not_write_to_it(stash: Stash) -> None:
    stash.a = [[0]]
    stash.b = [["b"]]
    a = stash.a
    a.extend(stash.b)
    a[-1].append("X")
    assert stash.a == [[0], ["b", "X"]]
    assert stash.b == [["b"]]


def test_storing_another_keys_proxy_in_a_dict_copies_it(stash: Stash) -> None:
    stash.c = {}
    stash.d = [1]
    c = stash.c
    c["k"] = stash.d
    c["k"].append(9)
    assert stash.c == {"k": [1, 9]}
    assert stash.d == [1]


def test_setdefault_with_another_keys_proxy_copies_it(stash: Stash) -> None:
    stash.a = [1]
    b = stash.setdefault("b", stash.a)
    b.append(2)
    assert stash.a == [1]
    assert stash.b == [1, 2]


def test_setdefault_does_not_alias_the_callers_object(stash: Stash) -> None:
    default: list[int] = []
    result = stash.setdefault("tags", default)
    result.append(1)
    assert default == []
    assert stash.tags == [1]


def test_callers_object_is_not_shared_with_the_snapshot(stash: Stash) -> None:
    stash.rows = []
    rows = stash.rows
    item = {"n": 1}
    rows.append(item)
    item["n"] = 2  # must not leak into the next save
    rows.append({"n": 3})
    assert stash.rows == [{"n": 1}, {"n": 3}]


@pytest.mark.parametrize(
    ("setup", "mutate"),
    [
        ([], lambda p: p.append(object())),
        ([], lambda p: p.extend([1, object()])),
        ([], lambda p: p.insert(0, object())),
        ([0], lambda p: p.__setitem__(0, object())),
        ([0], lambda p: p.__setitem__(slice(0, 1), [object()])),
        ([], lambda p: p.__iadd__([object()])),
        ({}, lambda p: p.__setitem__("k", object())),
        ({}, lambda p: p.update(k=object())),
        ({}, lambda p: p.setdefault("k", object())),
        ({}, lambda p: p.__ior__({"k": object()})),
        (set(), lambda p: p.add(object())),
        (set(), lambda p: p.update({object()})),
        (set(), lambda p: p.__ior__({object()})),
        (set(), lambda p: p.__ixor__({object()})),
        (set(), lambda p: p.symmetric_difference_update({object()})),
    ],
)
def test_unstorable_value_leaves_proxy_usable(stash: Stash, setup: Any, mutate: Any) -> None:
    stash.v = setup
    proxy = stash.v
    with pytest.raises(UnsupportedTypeError):
        mutate(proxy)
    assert proxy == setup  # the snapshot did not change
    assert stash.v == setup
    if isinstance(setup, list):
        proxy.append(2)
        assert stash.v == [*setup, 2]


def test_appending_a_proxy_to_itself_stores_a_copy(stash: Stash) -> None:
    stash.a = [1]
    a = stash.a
    a.append(a)
    assert stash.a == [1, [1]]


# -- what proxies hand out ---------------------------------------------------


def test_list_inside_tuple_is_proxied(stash: Stash) -> None:
    stash.x = {"t": ([1],)}
    stash.x["t"][0].append(2)
    assert stash.x == {"t": ([1, 2],)}


def test_top_level_tuple_children_are_proxied(stash: Stash) -> None:
    stash.pair = ([1], {"a": 1})
    pair = stash.pair
    assert isinstance(pair, tuple)
    pair[0].append(2)
    pair[1]["b"] = 2
    assert stash.pair == ([1, 2], {"a": 1, "b": 2})


def test_slice_is_detached(stash: Stash) -> None:
    stash.y = [[1], [2]]
    y = stash.y
    part = y[0:1]
    part[0].append(9)
    y.append([3])  # a later save must not pick up the slice's change
    assert stash.y == [[1], [2], [3]]


@pytest.mark.parametrize(
    "make_copy",
    [
        lambda p: p.copy(),
        copy.copy,
        lambda p: p + [],
        lambda p: [] + p,
        lambda p: p * 1,
    ],
)
def test_list_copies_are_detached(stash: Stash, make_copy: Any) -> None:
    stash.y = [[1]]
    y = stash.y
    plain = make_copy(y)
    plain[0].append(9)
    y.append([2])
    assert stash.y == [[1], [2]]


@pytest.mark.parametrize("make_copy", [lambda p: p | {}, lambda p: {} | p, lambda p: p.copy()])
def test_dict_copies_are_detached(stash: Stash, make_copy: Any) -> None:
    stash.cfg = {"a": [1]}
    cfg = stash.cfg
    plain = make_copy(cfg)
    plain["a"].append(9)
    cfg["b"] = 2
    assert stash.cfg == {"a": [1], "b": 2}


# -- batch interaction ---------------------------------------------------------


def test_mutations_in_batch_encode_and_write_once(stash: Stash) -> None:
    stash.big = []
    big = stash.big
    statements = _writes(stash)
    with stash.batch():
        for i in range(500):
            big.append(i)
    assert _count_writes(statements) == 1
    assert stash.big == list(range(500))


def test_deferred_save_is_visible_to_reads_in_the_batch(stash: Stash) -> None:
    stash.tags = []
    with stash.batch():
        tags = stash.tags
        tags.append(1)
        assert stash.tags == [1]
        assert stash.to_dict() == {"tags": [1]}


def test_deferred_save_then_assignment_conflicts_at_commit(stash: Stash) -> None:
    stash.tags = []
    with pytest.raises(ConflictError), stash.batch():
        tags = stash.tags
        tags.append(1)
        stash.tags = ["replaced"]  # flushes the pending save first
        tags.append(2)  # pending again; conflicts when the batch commits
    assert stash.tags == []  # the whole batch rolled back


def test_proxy_mutated_in_rolled_back_batch_is_stale(stash: Stash) -> None:
    stash.t = []
    t = stash.t
    with pytest.raises(RuntimeError), stash.batch():
        t.append(1)
        raise RuntimeError("boom")
    assert stash.t == []
    with pytest.raises(ConflictError, match="could not be saved or was rolled back"):
        t.append(2)
    assert stash.t == []


def test_proxy_flushed_in_rolled_back_batch_is_stale(stash: Stash) -> None:
    stash.t = []
    t = stash.t
    with pytest.raises(RuntimeError), stash.batch():
        t.append(1)
        assert stash.t == [1]  # forces the flush
        raise RuntimeError("boom")
    with pytest.raises(ConflictError):
        t.append(2)
    assert stash.t == []


def test_close_inside_batch_discards_deferred_saves(tmp_path: Any) -> None:
    path = tmp_path / "s.db"
    stash = Stash(path)
    stash.t = []
    t = stash.t
    with pytest.raises(RuntimeError), stash.batch():
        t.append(1)
        stash.close()
        raise RuntimeError("original error is not masked")
    reopened = Stash(path)
    assert reopened.t == []
    reopened.close()


def test_deferred_save_is_flushed_before_prefix_reads(stash: Stash) -> None:
    stash.cfg.tags = []
    with stash.batch():
        tags = stash.cfg.tags
        tags.append(1)
        assert stash.cfg.to_dict() == {"tags": [1]}
        tags.append(2)
        stash.cfg.clear()  # flushes, then deletes
    assert "cfg" not in stash


# -- review follow-ups -----------------------------------------------------------


def test_lone_surrogate_is_rejected_before_the_container_changes(stash: Stash) -> None:
    stash.l = []
    items = stash.l
    with pytest.raises(StashError, match="surrogate"):
        items.append("\ud800")
    assert items == []
    with pytest.raises(StashError, match="surrogate"):
        items.append({"\ud800": 1})
    items.append("ok")
    assert stash.l == ["ok"]


def test_nan_dict_key_setdefault_and_setitem(stash: Stash) -> None:
    stash.d = {}
    d = stash.d
    nan = float("nan")
    assert d.setdefault(nan, 0) == 0
    assert len(d) == 1
    d[next(iter(d.keys()))] = 5  # the stored key is reused, not duplicated
    assert len(d) == 1
    assert list(stash.d.values()) == [5]


def test_failed_flush_marks_the_proxy_stale(stash: Stash, monkeypatch: pytest.MonkeyPatch) -> None:
    stash.t = []
    with stash.batch():
        t = stash.t
        t.append(1)  # deferred
        with monkeypatch.context() as patch:
            patch.setattr(stash._store, "replace", _failing_replace)
            with pytest.raises(StorageError):
                stash.get("t")  # its flush fails
    with pytest.raises(ConflictError, match="could not be saved or was rolled back"):
        t.append(2)
    assert stash.t == []


def _failing_replace(*args: object) -> bool:
    raise StorageError("simulated")


def test_mutation_after_reassignment_in_batch_raises_at_the_mutation(stash: Stash) -> None:
    stash.lst = [1]
    with stash.batch():
        old = stash.lst
        stash.lst = [5]
        with pytest.raises(ConflictError):
            old.append(2)
        stash.y = 1  # unrelated writes are unaffected
    assert stash.to_dict() == {"lst": [5], "y": 1}


def test_proxy_flushed_then_rolled_back_reports_rollback(stash: Stash) -> None:
    stash.items = []
    p = stash.items
    with pytest.raises(KeyError), stash.batch():
        p.append(1)
        stash.get("items")  # flushes p inside the batch
        raise KeyError("boom")
    with pytest.raises(ConflictError, match="could not be saved or was rolled back"):
        p.append(2)


def test_proxy_flushed_in_released_savepoint_is_stale_after_outer_rollback(stash: Stash) -> None:
    stash.items = []
    p = stash.items
    with pytest.raises(KeyError), stash.batch():
        with stash.batch():
            p.append(1)  # flushed when the inner batch is released
        raise KeyError("boom")
    with pytest.raises(ConflictError, match="could not be saved or was rolled back"):
        p.append(2)


def test_proxy_flushed_before_a_failed_savepoint_stays_valid(stash: Stash) -> None:
    stash.items = []
    with stash.batch():
        p = stash.items
        p.append(1)
        try:
            with stash.batch():  # flushes p before the savepoint
                raise ValueError
        except ValueError:
            pass
        p.append(2)
    assert stash.items == [1, 2]


def test_unchanged_set_with_different_encoding_order_does_not_conflict(stash: Stash) -> None:
    stash.seen = {"a", "b"}
    seen = stash.seen
    binding = seen._save.__self__
    # Pretend another process (another hash seed) wrote this snapshot: same
    # set, elements in the opposite order to how this process encodes it.
    codec, payload = encode({"a", "b"})
    items = json.loads(payload)["items"]
    binding._row = (codec, json.dumps({"__stash__": "set", "items": items[::-1]}))
    stash.seen = {"a", "b", "c"}  # then that process changed the value
    seen.discard("zzz")  # changes nothing: no write, no conflict
    assert stash.seen == {"a", "b", "c"}
    with pytest.raises(ConflictError):
        seen.add("d")  # a real change on a stale snapshot still conflicts


def test_foreign_task_access_does_not_drop_a_pending_save(stash: Stash) -> None:
    import asyncio

    stash.t = []

    async def scenario() -> None:
        entered = asyncio.Event()
        release = asyncio.Event()

        async def batcher() -> None:
            with stash.batch():
                t = stash.t
                t.append(1)  # deferred
                entered.set()
                await release.wait()

        async def reader() -> None:
            await entered.wait()
            try:
                with pytest.raises(StashError, match="another asyncio task"):
                    stash.get("t")
            finally:
                release.set()

        await asyncio.gather(batcher(), reader())

    asyncio.run(scenario())
    assert stash.t == [1]


def test_concatenating_two_keys_detaches_both_operands(stash: Stash) -> None:
    stash.a = [[0]]
    stash.b = [[1]]
    combined = stash.a + stash.b
    combined[1].append(99)
    reverse = stash.b.__radd__(stash.a)
    reverse[0].append(98)
    assert stash.a == [[0]]
    assert stash.b == [[1]]


def test_merging_two_keys_detaches_both_operands(stash: Stash) -> None:
    stash.c = {"x": [0]}
    stash.d = {"y": [1]}
    merged = stash.c | stash.d
    merged["y"].append(99)
    reverse = stash.d.__ror__(stash.c)
    reverse["x"].append(98)
    assert stash.c == {"x": [0]}
    assert stash.d == {"y": [1]}


def test_two_reads_mutated_in_a_batch_conflict_at_the_mutation(stash: Stash) -> None:
    stash.l = [1]
    with stash.batch():
        stash.other = 1
        first = stash.l
        second = stash.l
        first.append(2)
        with pytest.raises(ConflictError, match="single read"):
            second.append(3)
        first.append(4)  # the first read is still good
    assert stash.l == [1, 2, 4]
    assert stash.other == 1  # unrelated writes were not rolled back


def test_setdefault_returns_scalar_default_unchanged(stash: Stash) -> None:
    import enum

    class Mode(enum.IntEnum):
        FAST = 1

    assert stash.setdefault("mode", Mode.FAST) is Mode.FAST
    assert stash.mode == 1  # a later read gets the stored base type


def test_registered_tuple_subclass_keeps_its_type(stash: Stash) -> None:
    from collections import namedtuple

    from objstash import register_type

    pair = namedtuple("pair", "x y")  # noqa: PYI024
    register_type(pair, "test-pair", list, lambda v: pair(*v))
    stash.a = pair(1, 2)
    assert type(stash.a) is pair
    stash.items = [pair(3, 4)]
    assert type(stash.items[0]) is pair
    assert stash.items[0].x == 3


def test_reinserting_a_nested_proxy_keeps_it_connected(stash: Stash) -> None:
    stash.d = {}
    d = stash.d
    d["k"] = [1]
    inner = d["k"]
    d["k"] = inner
    inner.append(2)
    d.update(k=inner)
    inner.append(3)
    d |= {"k": inner}
    inner.append(4)
    assert stash.d == {"k": [1, 2, 3, 4]}

    stash.rows = [[0]]
    rows = stash.rows
    first = rows[0]
    rows[0] = first
    first.append(1)
    assert stash.rows == [[0, 1]]


def test_reinserting_a_proxy_into_itself_stores_a_copy(stash: Stash) -> None:
    stash.cfg = {"inner": {"x": 1}}
    cfg = stash.cfg
    inner = cfg["inner"]
    inner["self"] = cfg  # would make the value contain itself: copied instead
    assert stash.cfg == {"inner": {"x": 1, "self": {"inner": {"x": 1}}}}
    rows = stash.setdefault("rows", [[1]])
    rows[0] = rows  # same, for lists
    assert stash.rows == [[[1]]]


def test_proxy_from_another_read_of_the_same_key_is_copied(stash: Stash) -> None:
    stash.d = {"k": [1]}
    first, second = stash.d, stash.d
    first["copy"] = second["k"]  # a different read: detached, not shared
    first["copy"].append(2)
    assert stash.d == {"k": [1], "copy": [1, 2]}


def test_many_held_proxies_in_one_batch_scale_linearly(stash: Stash) -> None:
    # Regression: per-key checks scanned every pending entry (quadratic).
    count = 3000
    for i in range(count):
        stash[f"l{i}"] = []
    statements = _writes(stash)
    with stash.batch():
        held = [stash[f"l{i}"] for i in range(count)]
        for proxy in held:
            proxy.append(1)
        for i in range(count):
            stash.get(f"l{i}")
    assert _count_writes(statements) == count
    assert stash["l0"] == [1]


def test_reaches_handles_shared_and_nested_objects() -> None:
    from objstash._proxies import _reaches

    shared: list[Any] = [1]
    target: dict[str, Any] = {}
    root = {"a": shared, "b": shared, "c": ({"deep": [target]},)}
    assert _reaches(root, target)
    assert not _reaches(root, [1])  # equal but not the same object


def test_nan_set_element_is_matched_not_duplicated(stash: Stash) -> None:
    stash.st = {float("nan")}
    st = stash.st
    stored = next(iter(st))
    st.add(stored)
    st |= {stored}
    st.update([stored])
    assert len(stash.st) == 1
    st.symmetric_difference_update({stored})
    assert stash.st == set()
    stash.st2 = {float("nan")}
    st2 = stash.st2
    st2 ^= {next(iter(st2))}
    assert stash.st2 == set()


def test_assignments_in_a_batch_do_not_flush_held_proxies(stash: Stash) -> None:
    from unittest import mock

    from objstash import _codecs, _namespace

    stash.big = []
    with mock.patch.object(_namespace, "encode", wraps=_codecs.encode) as spy:
        with stash.batch():
            big = stash.big
            for i in range(5):
                big.append(i)
                stash.cnt = i
        # 5 assignments + 1 deferred save of "big" (and one setup read check).
        big_encodes = [c for c in spy.call_args_list if isinstance(c.args[0], list)]
    assert len(big_encodes) == 1
    assert stash.big == [0, 1, 2, 3, 4]
    assert stash.cnt == 4


def test_failed_internal_write_keeps_other_pending_saves(stash: Stash) -> None:
    stash.tags = []
    with stash.batch():
        tags = stash.tags
        tags.append(1)  # deferred
        with pytest.raises(StashError):
            stash["x.y"] = "\ud800"  # fails inside the assignment's savepoint
        tags.append(2)
    assert stash.tags == [1, 2]


def test_save_flushed_by_an_assignment_is_stale_after_rollback(stash: Stash) -> None:
    stash.cfg.tags = []
    tags = stash.cfg.tags
    with pytest.raises(KeyError), stash.batch():
        tags.append(1)  # deferred
        stash.cfg = 1  # its delete_prefix flushes cfg.tags inside the assignment
        raise KeyError("boom")
    assert stash.cfg.tags == []
    with pytest.raises(ConflictError, match="could not be saved or was rolled back"):
        tags.append(2)
