"""Tests for transparent mutation persistence (phase 3)."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable, Iterator, MutableMapping, MutableSequence, MutableSet
from pathlib import Path
from typing import Any

import pytest

from objstash import ConflictError, Stash


@pytest.fixture
def stash() -> Iterator[Stash]:
    instance = Stash(":memory:")
    yield instance
    instance.close()


# -- lists ------------------------------------------------------------------


def test_list_append_persists(stash: Stash) -> None:
    stash.tags = []
    stash.tags.append("x")
    stash.tags.append("y")
    assert stash.tags == ["x", "y"]


def test_list_all_mutators_persist(stash: Stash) -> None:
    stash.nums = [3, 1, 2]
    stash.nums.extend([5, 4])
    stash.nums.insert(0, 0)
    stash.nums.remove(3)
    stash.nums.sort()
    assert stash.nums == [0, 1, 2, 4, 5]
    stash.nums.reverse()
    assert stash.nums == [5, 4, 2, 1, 0]
    popped = stash.nums.pop()
    assert popped == 0
    assert stash.nums == [5, 4, 2, 1]
    stash.nums[0] = 9
    assert stash.nums == [9, 4, 2, 1]
    del stash.nums[1]
    assert stash.nums == [9, 2, 1]
    stash.nums.clear()
    assert stash.nums == []


def test_list_iadd_and_imul_persist(stash: Stash) -> None:
    stash.a = [1]
    stash.a += [2, 3]
    assert stash.a == [1, 2, 3]
    stash.b = [0]
    stash.b *= 3
    assert stash.b == [0, 0, 0]


def test_list_persists_to_disk(tmp_path: Path) -> None:
    db = str(tmp_path / "p.db")
    first = Stash(db)
    first.tags = []
    first.tags.append("saved")
    first.close()

    second = Stash(db)
    assert second.tags == ["saved"]
    second.close()


# -- dicts ------------------------------------------------------------------


def test_dict_setitem_persists(stash: Stash) -> None:
    stash.config = {}
    stash.config["theme"] = "dark"
    stash.config["lang"] = "en"
    assert stash.config == {"theme": "dark", "lang": "en"}


def test_dict_mutators_persist(stash: Stash) -> None:
    stash.d = {"a": 1}
    stash.d.update({"b": 2, "c": 3})
    assert stash.d == {"a": 1, "b": 2, "c": 3}
    assert stash.d.pop("a") == 1
    assert "a" not in stash.d
    stash.d.setdefault("z", 9)
    assert stash.d["z"] == 9
    stash.d.setdefault("z", 100)  # existing, unchanged
    assert stash.d["z"] == 9
    del stash.d["b"]
    assert stash.d == {"c": 3, "z": 9}
    stash.d |= {"w": 0}
    assert stash.d["w"] == 0
    stash.d.clear()
    assert stash.d == {}


# -- sets -------------------------------------------------------------------


def test_set_mutators_persist(stash: Stash) -> None:
    stash.s = {1, 2}
    stash.s.add(3)
    stash.s.discard(1)
    assert stash.s == {2, 3}
    stash.s.update({4, 5})
    assert stash.s == {2, 3, 4, 5}
    stash.s -= {4, 5}
    assert stash.s == {2, 3}
    stash.s |= {9}
    assert 9 in stash.s
    stash.s.remove(9)
    assert 9 not in stash.s
    stash.s.clear()
    assert stash.s == set()


# -- nested -----------------------------------------------------------------


def test_nested_container_mutation_persists(stash: Stash) -> None:
    stash.cfg = {"users": [{"name": "a"}]}
    stash.cfg["users"][0]["name"] = "b"
    stash.cfg["users"].append({"name": "c"})
    assert stash.cfg == {"users": [{"name": "b"}, {"name": "c"}]}


def test_deeply_nested_list_in_dict_in_list(stash: Stash) -> None:
    stash.data = [{"items": []}]
    stash.data[0]["items"].append(42)
    assert stash.data == [{"items": [42]}]


def test_container_inside_namespace_persists(stash: Stash) -> None:
    stash.profile.tags = []
    stash.profile.tags.append("admin")
    assert stash.profile.tags == ["admin"]
    assert stash.profile.to_dict() == {"tags": ["admin"]}


# -- aliasing & snapshots ---------------------------------------------------


def test_alias_from_same_read_shares_state(stash: Stash) -> None:
    stash.tags = []
    alias = stash.tags
    alias.append("x")
    assert stash.tags == ["x"]


def test_stale_snapshot_raises_instead_of_overwriting(stash: Stash) -> None:
    stash.tags = ["a"]
    first = stash.tags
    stash.tags = ["b"]  # overwrite via a new assignment
    with pytest.raises(ConflictError, match="'tags'"):
        first.append("c")
    # The newer value survives; the stale snapshot did not overwrite it.
    assert stash.tags == ["b"]


# -- interop ----------------------------------------------------------------


def test_proxy_is_equal_to_plain_container(stash: Stash) -> None:
    stash.tags = ["a", "b"]
    assert stash.tags == ["a", "b"]
    assert list(stash.tags) == ["a", "b"]
    assert len(stash.tags) == 2
    assert "a" in stash.tags


def test_assigning_a_proxy_stores_its_value(stash: Stash) -> None:
    stash.a = [1, 2, 3]
    stash.b = stash.a  # assigning a proxy must store the underlying list
    assert stash.b == [1, 2, 3]
    stash.a.append(4)
    assert stash.b == [1, 2, 3]  # independent copy, not a live link


def test_dict_values_and_items_are_wrapped(stash: Stash) -> None:
    stash.cfg = {"a": [1]}
    for value in stash.cfg.values():
        value.append(2)
    assert stash.cfg == {"a": [1, 2]}


def test_list_iteration_yields_mutable_children(stash: Stash) -> None:
    stash.rows = [[1], [2]]
    for row in stash.rows:
        row.append(0)
    assert stash.rows == [[1, 0], [2, 0]]


def test_to_dict_returns_plain_containers(stash: Stash) -> None:
    stash.cfg = {"tags": [1, 2]}
    plain = stash.to_dict()
    assert plain == {"cfg": {"tags": [1, 2]}}
    assert type(plain["cfg"]) is dict
    assert type(plain["cfg"]["tags"]) is list


def test_setdefault_returns_mutable_container(stash: Stash) -> None:
    tags = stash.setdefault("tags", [])
    tags.append("x")
    assert stash.tags == ["x"]


def test_list_slice_returns_plain_copy(stash: Stash) -> None:
    stash.nums = [1, 2, 3, 4]
    chunk = stash.nums[1:3]
    assert chunk == [2, 3]
    chunk.append(99)  # must NOT affect the stored list
    assert stash.nums == [1, 2, 3, 4]


def test_list_concatenation_returns_plain_list(stash: Stash) -> None:
    stash.nums = [1, 2]
    combined = stash.nums + [3]
    assert combined == [1, 2, 3]
    assert stash.nums == [1, 2]  # unchanged


def test_repr_shows_underlying_value(stash: Stash) -> None:
    stash.tags = ["a"]
    assert repr(stash.tags) == "['a']"


def test_list_reversed(stash: Stash) -> None:
    stash.nums = [1, 2, 3]
    assert list(reversed(stash.nums)) == [3, 2, 1]


def test_dict_keys_items_iter(stash: Stash) -> None:
    stash.d = {"a": 1, "b": 2}
    assert set(stash.d.keys()) == {"a", "b"}
    assert dict(stash.d.items()) == {"a": 1, "b": 2}
    assert set(stash.d) == {"a", "b"}  # __iter__ yields keys
    assert dict(stash.d) == {"a": 1, "b": 2}  # via keys() + __getitem__


def test_dict_get_returns_default_and_value(stash: Stash) -> None:
    stash.d = {"a": 1}
    assert stash.d.get("missing") is None
    assert stash.d.get("missing", 7) == 7
    assert stash.d.get("a") == 1


def test_dict_popitem(stash: Stash) -> None:
    stash.d = {"a": 1}
    key, value = stash.d.popitem()
    assert (key, value) == ("a", 1)
    assert stash.d == {}


def test_set_iter_pop_and_algebra(stash: Stash) -> None:
    stash.s = {1, 2, 3}
    assert set(stash.s) == {1, 2, 3}
    popped = stash.s.pop()
    assert popped in {1, 2, 3}
    assert len(stash.s) == 2

    stash.t = {1, 2, 3, 4}
    stash.t &= {2, 3, 4, 5}
    assert stash.t == {2, 3, 4}
    stash.t ^= {3, 9}
    assert stash.t == {2, 4, 9}


def test_proxy_equals_proxy(stash: Stash) -> None:
    stash.a = [1, 2]
    stash.b = [1, 2]
    assert stash.a == stash.b
    stash.c = [9]
    assert stash.a != stash.c


# -- write counts --------------------------------------------------------------


def _record_statements(stash: Stash) -> list[str]:
    """Capture every SQL statement the stash's connection executes from now on."""
    statements: list[str] = []
    stash._store._conn.set_trace_callback(statements.append)
    return statements


def _writes(statements: list[str]) -> list[str]:
    return [sql for sql in statements if sql.startswith(("INSERT", "UPDATE", "DELETE"))]


def test_augmented_assignment_writes_once(stash: Stash) -> None:
    # Regression: `+=` saved in the proxy's __iadd__ and again when Python
    # reassigned the attribute.
    stash.tags = ["a"]
    statements = _record_statements(stash)
    stash.tags += ["b"]
    assert len(_writes(statements)) == 1
    assert stash.tags == ["a", "b"]


def test_reassigning_identical_value_writes_nothing(stash: Stash) -> None:
    stash.theme = "dark"
    statements = _record_statements(stash)
    stash.theme = "dark"
    assert _writes(statements) == []


def test_reassigning_stale_proxy_still_writes(stash: Stash) -> None:
    # The skip compares against what is stored, not where the proxy came from.
    stash.tags = ["a"]
    stale = stash.tags
    stash.tags = ["replaced"]
    stash.tags = stale
    assert stash.tags == ["a"]


# -- container ABCs, copies, and the non-mutating API --------------------------


def test_proxies_satisfy_collection_abcs(stash: Stash) -> None:
    stash.items = [1]
    stash.cfg = {"a": 1}
    stash.tags = {"x"}
    assert isinstance(stash.items, MutableSequence)
    assert isinstance(stash.cfg, MutableMapping)
    assert isinstance(stash.tags, MutableSet)


@pytest.mark.parametrize("make_copy", [lambda v: v.copy(), copy.copy, copy.deepcopy])
@pytest.mark.parametrize(
    ("value", "kind"),
    [([1, [2]], list), ({"a": {"b": 1}}, dict), ({1, 2}, set)],
)
def test_copies_are_plain_and_detached(
    stash: Stash, make_copy: Callable[[Any], Any], value: Any, kind: type
) -> None:
    stash.v = value
    duplicate = make_copy(stash.v)
    assert type(duplicate) is kind
    assert duplicate == value
    json_safe = kind is not set
    if json_safe:
        json.dumps(duplicate)  # the point of a plain copy


def test_deepcopy_does_not_write_back(stash: Stash) -> None:
    # Regression: deepcopy cloned the proxy with its save callback.
    stash.cfg = {"a": {"b": 1}}
    duplicate = copy.deepcopy(stash.cfg)
    duplicate["a"]["b"] = 2
    assert stash.cfg == {"a": {"b": 1}}


def test_list_read_only_api(stash: Stash) -> None:
    stash.items = [1, 2, [3], 2]
    items = stash.items
    assert items.index(2) == 1
    assert items.index(2, 2) == 3
    assert items.index([3]) == 2
    assert items.index(items[2]) == 2  # a proxied element is found too
    assert items.count(2) == 2
    assert [0] + items == [0, 1, 2, [3], 2]
    assert items * 2 == [1, 2, [3], 2] * 2
    assert 2 * items == [1, 2, [3], 2] * 2


def test_dict_views_and_merge_operators(stash: Stash) -> None:
    stash.cfg = {"a": [1], "b": 2}
    cfg = stash.cfg
    assert list(cfg.values()) == [[1], 2]
    assert dict(cfg.items()) == {"a": [1], "b": 2}
    assert cfg | {"c": 3} == {"a": [1], "b": 2, "c": 3}
    assert {"z": 0} | cfg == {"z": 0, "a": [1], "b": 2}
    # Values reached through a view are still proxies, so mutation persists.
    for value in cfg.values():
        if isinstance(value, MutableSequence):
            value.append(9)
    assert stash.cfg["a"] == [1, 9]


def test_set_operators_return_plain_sets(stash: Stash) -> None:
    # Regression: `stash.tags | {...}` raised TypeError.
    stash.tags = {1, 2}
    tags = stash.tags
    for result, expected in [
        (tags | {3}, {1, 2, 3}),
        (tags & {2, 3}, {2}),
        (tags - {1}, {2}),
        (tags ^ {2, 3}, {1, 3}),
        ({3} | tags, {1, 2, 3}),
        (tags.union({3}), {1, 2, 3}),
        (tags.intersection({2, 3}), {2}),
        (tags.difference({1}), {2}),
        (tags.symmetric_difference({2, 3}), {1, 3}),
    ]:
        assert type(result) is set
        assert result == expected
    assert tags.issubset({1, 2, 3})
    assert tags.issuperset({1})
    assert tags <= {1, 2, 3}
    assert tags.isdisjoint({7})
    assert stash.tags == {1, 2}  # none of the above mutated anything


@pytest.mark.parametrize(
    ("method", "arg", "expected"),
    [
        ("intersection_update", {2, 3}, {2}),
        ("difference_update", {1}, {2}),
        ("symmetric_difference_update", {2, 3}, {1, 3}),
    ],
)
def test_set_update_methods_persist(
    stash: Stash, method: str, arg: set[int], expected: set[int]
) -> None:
    stash.tags = {1, 2}
    getattr(stash.tags, method)(arg)
    assert stash.tags == expected


def test_in_place_set_operators_accept_another_proxy(stash: Stash) -> None:
    stash.a = {1, 2}
    stash.b = {2, 3}
    tags = stash.a
    tags |= stash.b
    assert stash.a == {1, 2, 3}
    tags &= stash.b
    assert stash.a == {2, 3}
    tags ^= stash.b
    assert stash.a == set()
    stash.a = {1, 2}
    tags = stash.a
    tags -= stash.b
    assert stash.a == {1}
