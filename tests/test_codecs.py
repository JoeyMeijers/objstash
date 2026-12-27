"""Tests for the serialization layer (round-trips, edge cases, errors)."""

from __future__ import annotations

import datetime
import enum
import json
import math
import pathlib
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, NamedTuple

import pytest

from objstash import (
    Stash,
    StashError,
    UnsupportedTypeError,
    _codecs,
    register_dataclass,
    register_type,
)
from objstash._codecs import decode, encode


def roundtrip(value: object) -> Any:
    return decode(*encode(value))


@pytest.mark.parametrize(
    "value",
    [
        None,
        True,
        False,
        0,
        -123,
        2**70,  # arbitrary-precision int
        3.14,
        -0.0,
        "",
        "héllo 🐍",
        [],
        [1, "two", None, [3, 4]],
        {},
        {"a": 1, "nested": {"b": [1, 2]}},
    ],
)
def test_json_native_roundtrip(value: object) -> None:
    assert roundtrip(value) == value


def test_float_specials_roundtrip() -> None:
    assert math.isnan(roundtrip(float("nan")))
    assert roundtrip(float("inf")) == float("inf")
    assert roundtrip(float("-inf")) == float("-inf")


def test_tuple_stays_tuple() -> None:
    result = roundtrip((1, 2, 3))
    assert result == (1, 2, 3)
    assert isinstance(result, tuple)


def test_set_roundtrip() -> None:
    result = roundtrip({1, 2, 3})
    assert result == {1, 2, 3}
    assert isinstance(result, set)


def test_dict_with_int_keys_roundtrip() -> None:
    value = {1: "a", 2: "b"}
    result = roundtrip(value)
    assert result == value
    assert all(isinstance(k, int) for k in result)


def test_dict_with_tuple_keys_roundtrip() -> None:
    value = {(1, 2): "x", (3, 4): "y"}
    assert roundtrip(value) == value


def test_dict_literal_reserved_key_roundtrip() -> None:
    # A user dict that happens to use our reserved tag must survive intact.
    value = {"__stash__": "set", "items": [1, 2]}
    assert roundtrip(value) == value


def test_builtin_type_roundtrips() -> None:
    now = datetime.datetime(2026, 6, 27, 14, 30, 5)
    assert roundtrip(now) == now
    assert roundtrip(datetime.date(2026, 6, 27)) == datetime.date(2026, 6, 27)
    assert roundtrip(datetime.time(14, 30)) == datetime.time(14, 30)
    assert roundtrip(Decimal("3.14159")) == Decimal("3.14159")
    some_uuid = uuid.uuid4()
    assert roundtrip(some_uuid) == some_uuid
    assert roundtrip(b"\x00\x01binary\xff") == b"\x00\x01binary\xff"


def test_datetime_and_date_are_distinct_codecs() -> None:
    # datetime is a subclass of date; exact-type lookup must not confuse them.
    result = roundtrip(datetime.datetime(2026, 1, 1, 12, 0, 0))
    assert isinstance(result, datetime.datetime)


def test_unsupported_type_raises() -> None:
    with pytest.raises(UnsupportedTypeError):
        encode(object())


def test_circular_reference_raises() -> None:
    data: list[object] = [1, 2]
    data.append(data)
    with pytest.raises(Exception, match="circular"):
        encode(data)


def test_payload_is_inspectable_json() -> None:
    codec, payload = encode({"theme": "dark"})
    assert codec == "json"
    assert payload == '{"theme":"dark"}'


def test_decode_rejects_unknown_storage_codec() -> None:
    with pytest.raises(Exception, match="codec"):
        decode("pickle", "{}")


def test_decode_rejects_unknown_tag() -> None:
    with pytest.raises(Exception, match="codec tag"):
        decode("json", '{"__stash__": "no-such-tag", "data": 1}')


def test_register_custom_type() -> None:
    class Point:
        def __init__(self, x: int, y: int) -> None:
            self.x, self.y = x, y

        def __eq__(self, other: object) -> bool:
            return isinstance(other, Point) and (self.x, self.y) == (other.x, other.y)

    register_type(Point, "test-point", lambda p: [p.x, p.y], lambda d: Point(d[0], d[1]))
    assert roundtrip(Point(1, 2)) == Point(1, 2)


def test_register_rejects_reserved_and_empty_tags() -> None:
    with pytest.raises(ValueError):
        register_type(complex, "set", lambda v: v, lambda v: v)
    with pytest.raises(ValueError):
        register_type(complex, "", lambda v: v, lambda v: v)


def test_register_rejects_tag_reuse_for_different_type() -> None:
    register_type(complex, "test-reuse", str, complex)
    with pytest.raises(ValueError):
        register_type(bytearray, "test-reuse", str, bytearray)


def test_codec_output_composes_with_builtin_codecs() -> None:
    # A custom codec whose encoded form contains another non-JSON type must
    # round-trip: codec output is recursed back through the registry.
    from dataclasses import asdict, dataclass

    @dataclass
    class Event:
        name: str
        when: datetime.datetime

    register_type(Event, "test-event", asdict, lambda d: Event(**d))
    original = Event("launch", datetime.datetime(2026, 6, 28, 9, 30))
    restored = roundtrip(original)
    assert restored == original
    assert isinstance(restored.when, datetime.datetime)


def test_codec_output_composes_with_structural_types() -> None:
    # Encoded form contains a set (a structural type), which must survive too.
    from dataclasses import asdict, dataclass

    @dataclass
    class Bag:
        items: set[int]

    register_type(Bag, "test-bag", asdict, lambda d: Bag(**d))
    restored = roundtrip(Bag({1, 2, 3}))
    assert restored == Bag({1, 2, 3})
    assert isinstance(restored.items, set)


# -- register_dataclass --------------------------------------------------------


def test_register_dataclass_roundtrip() -> None:
    @dataclass
    class Point:
        x: int
        y: int

    register_dataclass(Point, "test-dc-point")
    restored = roundtrip(Point(1, 2))
    assert restored == Point(1, 2)
    assert type(restored) is Point


def test_register_dataclass_keeps_nested_dataclass_types() -> None:
    # asdict() would flatten the nested Vertex into a dict before the codec
    # recursion sees it; register_dataclass must preserve it.
    @dataclass
    class Vertex:
        x: int

    @dataclass
    class Edge:
        start: Vertex
        end: Vertex
        when: datetime.datetime

    register_dataclass(Vertex, "test-dc-vertex")
    register_dataclass(Edge, "test-dc-edge")
    original = Edge(Vertex(1), Vertex(2), datetime.datetime(2026, 10, 24, 12, 0))
    restored = roundtrip(original)
    assert restored == original
    assert type(restored.start) is Vertex


def test_register_dataclass_keeps_structural_field_types() -> None:
    @dataclass
    class Shape:
        corners: tuple[int, ...]
        tags: set[str]

    register_dataclass(Shape, "test-dc-shape")
    restored = roundtrip(Shape((1, 2), {"a"}))
    assert restored == Shape((1, 2), {"a"})
    assert isinstance(restored.corners, tuple)


def test_register_dataclass_skips_init_false_fields() -> None:
    @dataclass
    class Box:
        width: int
        area: int = field(init=False)

        def __post_init__(self) -> None:
            self.area = self.width * self.width

    register_dataclass(Box, "test-dc-box")
    restored = roundtrip(Box(3))
    assert restored.area == 9


def test_register_dataclass_supports_frozen() -> None:
    @dataclass(frozen=True)
    class Frozen:
        value: str

    register_dataclass(Frozen, "test-dc-frozen")
    assert roundtrip(Frozen("v")) == Frozen("v")


def test_register_dataclass_persists_through_stash() -> None:
    @dataclass
    class Config:
        name: str

    register_dataclass(Config, "test-dc-config")
    stash = Stash(":memory:")
    stash.cfg = Config("prod")
    assert stash.cfg == Config("prod")
    stash.close()


def test_register_dataclass_list_of_dataclasses_persists_list_mutations() -> None:
    @dataclass
    class Item:
        name: str

    register_dataclass(Item, "test-dc-item")
    stash = Stash(":memory:")
    stash.items = [Item("a")]
    stash.items.append(Item("b"))
    stash.items[0] = Item("z")
    assert stash.items == [Item("z"), Item("b")]
    assert all(type(item) is Item for item in stash.items)
    stash.close()


def test_register_dataclass_field_mutation_inside_list_is_not_persisted() -> None:
    # Dataclasses are plain copies, not proxies: editing a field in place does
    # not write back. Pinned so a future change to this is deliberate.
    @dataclass
    class Counter:
        value: int

    register_dataclass(Counter, "test-dc-counter")
    stash = Stash(":memory:")
    stash.counters = [Counter(1)]
    stash.counters[0].value = 99
    assert stash.counters[0] == Counter(1)
    stash.close()


@pytest.mark.parametrize("not_a_dataclass_type", [int, object()])
def test_register_dataclass_rejects_non_dataclass_types(not_a_dataclass_type: Any) -> None:
    with pytest.raises(TypeError, match="dataclass"):
        register_dataclass(not_a_dataclass_type, "test-dc-bad")


def test_register_dataclass_rejects_dataclass_instance() -> None:
    @dataclass
    class Point:
        x: int

    with pytest.raises(TypeError, match="dataclass"):
        register_dataclass(Point(1), "test-dc-instance")  # type: ignore[arg-type]


# -- corrupt rows --------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        "{not json",  # invalid JSON
        '{"__stash__": "tuple"}',  # tagged object missing its items
        '{"__stash__": "datetime", "data": "not a date"}',  # codec rejects data
    ],
)
def test_corrupt_row_raises_stash_error_naming_the_key(payload: str) -> None:
    stash = Stash(":memory:")
    stash._store.put("cfg.broken", "json", payload)
    with pytest.raises(StashError, match="cannot read key 'cfg.broken'") as info:
        stash.cfg.broken  # noqa: B018 - the read itself is under test
    assert info.value.__cause__ is not None
    with pytest.raises(StashError, match="cannot read key 'cfg.broken'"):
        stash.to_dict()
    stash.close()


# -- 0.5.0: new builtin codecs, strict JSON, subclasses, error wrapping ----------


@pytest.mark.parametrize(
    "value",
    [
        frozenset({1, "a", (2, 3)}),
        frozenset(),
        {"fs": frozenset({frozenset({1})})},
        datetime.timedelta(days=-3, seconds=5, microseconds=7),
        datetime.timedelta(0),
        pathlib.Path("some/dir/file.txt"),
        bytearray(b"\x00\xffabc"),
        complex(1.5, -2),
        complex(float("inf"), 0),
    ],
)
def test_new_builtin_types_roundtrip(value: object) -> None:
    result = roundtrip(value)
    assert result == value
    assert type(result) is type(value)


@pytest.mark.parametrize("value", [float("inf"), float("-inf")])
def test_infinite_floats_are_stored_as_strict_json(value: float) -> None:
    _, payload = encode(value)
    json.loads(payload, parse_constant=_reject_constant)
    assert roundtrip(value) == value


def test_nan_is_stored_as_strict_json() -> None:
    _, payload = encode([float("nan")])
    json.loads(payload, parse_constant=_reject_constant)
    assert math.isnan(roundtrip([float("nan")])[0])


def test_legacy_bare_nan_payload_still_reads() -> None:
    assert math.isnan(decode("json", "NaN"))


def _reject_constant(name: str) -> Any:
    raise AssertionError(f"non-standard JSON constant {name}")


class Color(enum.IntEnum):
    RED = 1


class Point2(NamedTuple):
    x: int
    y: int


def test_unregistered_builtin_subclass_decays_to_base_type() -> None:
    assert type(roundtrip(Color.RED)) is int
    point = Point2(1, 2)
    assert roundtrip(point) == (1, 2)
    assert type(roundtrip(point)) is tuple


def test_registered_codec_wins_for_builtin_subclass() -> None:
    class Level(enum.IntEnum):
        LOW = 1
        HIGH = 2

    register_type(Level, "test-level", lambda v: v.name, lambda v: Level[v])
    assert roundtrip(Level.HIGH) is Level.HIGH
    assert roundtrip({"lvl": [Level.LOW]}) == {"lvl": [Level.LOW]}


def test_structural_tags_are_reserved() -> None:
    with pytest.raises(ValueError, match="reserved"):
        register_type(Color, "objstash:float", int, Color)


@pytest.mark.usefixtures("restore_registry")
def test_float_is_still_a_usable_user_tag() -> None:
    class Temperature(float):
        pass

    register_type(Temperature, "float", float, Temperature)
    assert type(roundtrip(Temperature(21.5))) is Temperature
    assert math.isnan(roundtrip(float("nan")))


def test_huge_int_raises_stash_error() -> None:
    with pytest.raises(StashError, match="cannot be stored"):
        encode(10**5000)


def test_deep_nesting_raises_stash_error() -> None:
    value: list[Any] = []
    for _ in range(5000):
        value = [value]
    with pytest.raises(StashError, match="nested too deeply"):
        encode(value)
    deep = "[" * 100_000 + "]" * 100_000
    with pytest.raises(StashError, match="nested too deeply"):
        decode("json", deep)


def test_failing_codec_encode_raises_stash_error() -> None:
    class Boom:
        pass

    def explode(_: object) -> str:
        raise AttributeError("no such attribute")

    register_type(Boom, "test-boom-encode", explode, lambda v: Boom())
    with pytest.raises(StashError, match="failed to encode") as info:
        encode(Boom())
    assert isinstance(info.value.__cause__, AttributeError)


def test_failing_codec_decode_raises_stash_error() -> None:
    class Bust:
        pass

    def explode(_: object) -> object:
        raise AttributeError("no such attribute")

    register_type(Bust, "test-bust-decode", lambda v: "x", explode)
    payload = encode(Bust())
    with pytest.raises(StashError, match="failed to decode"):
        decode(*payload)


def test_unsupported_type_message_names_the_package() -> None:
    with pytest.raises(UnsupportedTypeError, match=r"objstash\.register_type"):
        encode(object())


@pytest.fixture
def restore_registry() -> Iterator[None]:
    by_type, by_tag = dict(_codecs._BY_TYPE), dict(_codecs._BY_TAG)
    builtin_tags = set(_codecs._BUILTIN_TAGS)
    yield
    _codecs._BY_TYPE.clear()
    _codecs._BY_TYPE.update(by_type)
    _codecs._BY_TAG.clear()
    _codecs._BY_TAG.update(by_tag)
    _codecs._BUILTIN_TAGS.clear()
    _codecs._BUILTIN_TAGS.update(builtin_tags)


@pytest.mark.usefixtures("restore_registry")
def test_user_codec_registered_before_upgrade_keeps_working() -> None:
    # Before 0.5.0 this was the documented workaround for frozenset.
    register_type(frozenset, "frozenset", sorted, frozenset)
    assert roundtrip(frozenset({2, 1})) == frozenset({1, 2})


@pytest.mark.usefixtures("restore_registry")
def test_user_codec_can_take_over_a_builtin_tag() -> None:
    class MyPath:
        def __init__(self, text: str) -> None:
            self.text = text

    register_type(MyPath, "path", lambda p: p.text, MyPath)
    # Rows the application wrote with its own "path" codec still read as MyPath.
    assert isinstance(decode("json", '{"__stash__":"path","data":"a/b"}'), MyPath)
    # The built-in Path codec is gone, as it was before objstash had one.
    with pytest.raises(UnsupportedTypeError):
        encode(pathlib.Path("a"))
    # A user's own tag stays protected.
    with pytest.raises(ValueError, match="already registered"):
        register_type(Color, "path", int, Color)


@pytest.mark.usefixtures("restore_registry")
def test_codec_type_error_stays_a_type_error() -> None:
    class Strict:
        pass

    def reject(_: object) -> str:
        raise TypeError("malformed instance")

    register_type(Strict, "test-strict", reject, lambda v: Strict())
    with pytest.raises(TypeError, match="malformed instance") as info:
        encode(Strict())
    assert isinstance(info.value, UnsupportedTypeError)
    assert isinstance(info.value.__cause__, TypeError)


@pytest.mark.usefixtures("restore_registry")
def test_stash_error_from_codec_passes_through() -> None:
    class Wrapper:
        pass

    def encode_inner(_: object) -> str:
        encode(object())  # a codec that itself uses objstash and fails
        return ""

    def decode_inner(_: object) -> object:
        raise StashError("own error")

    register_type(Wrapper, "test-wrapper", encode_inner, decode_inner)
    with pytest.raises(UnsupportedTypeError, match="no codec registered for type 'object'"):
        encode(Wrapper())
    with pytest.raises(StashError, match="own error"):
        decode("json", '{"__stash__":"test-wrapper","data":""}')


@pytest.mark.usefixtures("restore_registry")
def test_registered_str_subclass_keeps_its_type_as_a_dict_key() -> None:
    class Shade(str, enum.Enum):
        RED = "red"

    register_type(Shade, "test-shade", lambda c: c.value, Shade)
    result = roundtrip({Shade.RED: 1, "plain": 2})
    assert type(next(iter(result))) is Shade
    assert result == {Shade.RED: 1, "plain": 2}
