"""Mutation proxies that persist in-place changes to stored containers.

Reading a stored ``list``/``dict``/``set`` returns a proxy wrapping the freshly
decoded value together with a ``save`` callback. Every mutating operation changes
the underlying container in place and then re-serializes the *whole top-level
value* to its key — JSON has no partial update, so the unit of persistence is the
key, not the sub-object.

Child containers are wrapped lazily on access and share the parent's ``save``
callback, so deep mutation persists too::

    stash.cfg = {"users": [{"name": "a"}]}
    stash.cfg["users"][0]["name"] = "b"   # rewrites the whole "cfg" value

Proxies are thin views over a point-in-time snapshot: a separate read decodes a
fresh copy. Aliases obtained from the *same* read share state; values fetched by
an earlier read are not retro-updated by a later write. Saving is a
compare-and-swap, so a stale snapshot raises ``ConflictError`` rather than
overwriting the newer value (ADR-0004).

Values entering a proxy are round-tripped through the codec first
(:func:`_detach`). That validates them *before* the container changes, so an
unserializable value leaves the snapshot untouched, and it copies them, so the
snapshot never shares objects with the caller or with another key's proxy.
For the same reason everything a proxy hands out that is not itself a proxy
(slices, ``copy()``, ``+``, ``|``) is a deep copy.

Each proxy also inherits from the matching ``collections.abc`` base
(``MutableSequence``, ``MutableMapping``, ``MutableSet``), so it passes
``isinstance`` checks against those ABCs and gains the full read-only API
(``index``, ``count``, set operators, comparisons). It is still *not* a
``list``/``dict``/``set`` instance; ``copy()``, :func:`copy.copy` and
:func:`copy.deepcopy` return plain containers for code that needs one (e.g.
``json.dumps``).

Proxies are detected by the serializer via the ``__stash_proxy__`` marker (a
duck-typed check that avoids a circular import), so assigning a proxy elsewhere
stores its underlying value.
"""

from __future__ import annotations

import copy
from collections.abc import (
    Callable,
    Iterable,
    Iterator,
    MutableMapping,
    MutableSequence,
    MutableSet,
)
from collections.abc import Set as AbstractSet
from typing import Any

from ._codecs import decode, encode
from ._exceptions import StashError


def _detach(value: Any) -> Any:
    """Return a stored-form copy of ``value``; raise if it cannot be stored.

    Equivalent to what a fresh read would return after saving ``value``:
    proxies become plain containers and nothing is shared with the original.
    """
    codec, payload = encode(value)
    try:
        payload.encode("utf-8")
    except UnicodeEncodeError as exc:
        # JSON accepts lone surrogates but SQLite cannot store them; refuse
        # now, before the container changes, rather than when it is saved.
        raise StashError(f"value contains a lone surrogate and cannot be stored: {exc}") from exc
    return decode(codec, payload)


def _reaches(root: Any, target: Any) -> bool:
    """Whether ``target`` is ``root`` or nested anywhere inside it (by identity)."""
    stack, seen = [root], set()
    while stack:
        node = stack.pop()
        if node is target:
            return True
        if id(node) in seen:
            continue
        seen.add(id(node))
        if isinstance(node, dict):
            stack.extend(node.values())
        elif isinstance(node, (list, tuple)):
            stack.extend(node)
    return False


def _plain(value: Any) -> Any:
    """Return a proxy's underlying container, or ``value`` unchanged.

    Builtin in-place operators (``set.__ior__`` and friends) only accept real
    containers, so ``stash.a |= stash.b`` must unwrap the right-hand side.
    """
    return value._data if isinstance(value, _Proxy) else value


def wrap(value: Any, save: Callable[[], None]) -> Any:
    """Wrap a container in a proxy bound to ``save``; return scalars unchanged."""
    if isinstance(value, list):
        return ListProxy(value, save)
    if isinstance(value, dict):
        return DictProxy(value, save)
    if isinstance(value, set):
        return SetProxy(value, save)
    if type(value) is tuple:
        # A tuple cannot change, but containers inside it can. Exact type only:
        # rebuilding a registered subclass (a namedtuple) would lose its type.
        return tuple(wrap(item, save) for item in value)
    return value


class _Proxy:
    """Shared behaviour for container proxies."""

    #: Marker used by the serializer to unwrap proxies without importing them.
    __stash_proxy__ = True

    __slots__ = ("_data", "_save")

    def __init__(self, data: Any, save: Callable[[], None]) -> None:
        self._data = data
        self._save = save

    def _wrap(self, value: Any) -> Any:
        return wrap(value, self._save)

    def _incoming(self, value: Any) -> Any:
        """Prepare a value that replaces an element of this container.

        A proxy from this same read (``d["k"] = d["k"]``) keeps its object, so
        changes made later through that proxy still reach the stored value
        (detaching it would silently cut them off), unless that would make the
        container contain itself. Everything else is detached.
        """
        if (
            isinstance(value, _Proxy)
            and value._save == self._save
            and not _reaches(value._data, self._data)
        ):
            return value._data
        return _detach(value)

    def __len__(self) -> int:
        return len(self._data)

    def __contains__(self, item: object) -> bool:
        return item in self._data

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _Proxy):
            other = other._data
        return bool(self._data == other)

    def __repr__(self) -> str:
        return repr(self._data)

    def copy(self) -> Any:
        """Return a plain, detached copy of the container.

        Deep rather than shallow: a shallow copy would share nested containers
        with the snapshot, and changes made through it would be written to the
        key by the next save.
        """
        return copy.deepcopy(self._data)

    def __copy__(self) -> Any:
        return copy.deepcopy(self._data)

    def __deepcopy__(self, memo: dict[int, Any]) -> Any:
        # Without this, deepcopy would clone the proxy along with its save
        # callback: a "copy" that silently rewrites the original key.
        return copy.deepcopy(self._data, memo)

    # Mutable, like the wrapped container.
    __hash__ = None  # type: ignore[assignment]


class ListProxy(_Proxy, MutableSequence[Any]):
    """A ``list`` view whose mutations are persisted."""

    __slots__ = ()

    def __getitem__(self, index: Any) -> Any:
        if isinstance(index, slice):
            # A detached copy; wrapping would be misleading.
            return copy.deepcopy(self._data[index])
        return self._wrap(self._data[index])

    def __setitem__(self, index: Any, value: Any) -> None:
        if isinstance(index, slice):
            self._data[index] = _detach(list(value))
        else:
            self._data[index] = self._incoming(value)
        self._save()

    def __delitem__(self, index: Any) -> None:
        del self._data[index]
        self._save()

    def __iter__(self) -> Iterator[Any]:
        return (self._wrap(item) for item in self._data)

    def __reversed__(self) -> Iterator[Any]:
        return (self._wrap(item) for item in reversed(self._data))

    def __add__(self, other: Any) -> list[Any]:
        combined: list[Any] = copy.deepcopy(self._data) + copy.deepcopy(list(_plain(other)))
        return combined

    def __radd__(self, other: Any) -> list[Any]:
        combined: list[Any] = copy.deepcopy(list(_plain(other))) + copy.deepcopy(self._data)
        return combined

    def __mul__(self, count: int) -> list[Any]:
        repeated: list[Any] = [copy.deepcopy(item) for item in self._data * count]
        return repeated

    __rmul__ = __mul__

    def index(self, value: Any, start: int = 0, stop: int | None = None) -> int:
        # Delegated rather than inherited: the ABC version wraps every item.
        stop = len(self._data) if stop is None else stop
        position: int = self._data.index(_plain(value), start, stop)
        return position

    def count(self, value: Any) -> int:
        occurrences: int = self._data.count(_plain(value))
        return occurrences

    def __iadd__(self, other: Any) -> ListProxy:
        self._data.extend(_detach(list(other)))
        self._save()
        return self

    def __imul__(self, count: int) -> ListProxy:
        self._data *= count
        self._save()
        return self

    def append(self, value: Any) -> None:
        self._data.append(_detach(value))
        self._save()

    def extend(self, values: Any) -> None:
        self._data.extend(_detach(list(values)))
        self._save()

    def insert(self, index: int, value: Any) -> None:
        self._data.insert(index, _detach(value))
        self._save()

    def remove(self, value: Any) -> None:
        self._data.remove(value)
        self._save()

    def pop(self, index: int = -1) -> Any:
        value = self._data.pop(index)
        self._save()
        return value

    def clear(self) -> None:
        self._data.clear()
        self._save()

    def sort(self, **kwargs: Any) -> None:
        self._data.sort(**kwargs)
        self._save()

    def reverse(self) -> None:
        self._data.reverse()
        self._save()


class DictProxy(_Proxy, MutableMapping[Any, Any]):
    """A ``dict`` view whose mutations are persisted."""

    __slots__ = ()

    def __getitem__(self, key: Any) -> Any:
        return self._wrap(self._data[key])

    def _stored_key(self, key: Any) -> Any:
        # Reuse the stored key when present: a detached copy of a NaN key
        # would not compare equal to it (NaN != NaN) and would add a new entry.
        return key if key in self._data else _detach(key)

    def __setitem__(self, key: Any, value: Any) -> None:
        self._data[self._stored_key(key)] = self._incoming(value)
        self._save()

    def __delitem__(self, key: Any) -> None:
        del self._data[key]
        self._save()

    def __iter__(self) -> Iterator[Any]:
        return iter(self._data)

    def keys(self) -> Any:
        return self._data.keys()

    def get(self, key: Any, default: Any = None) -> Any:
        if key in self._data:
            return self._wrap(self._data[key])
        return default

    def setdefault(self, key: Any, default: Any = None) -> Any:
        if key not in self._data:
            key = self._stored_key(key)
            self._data[key] = _detach(default)
            self._save()
        return self._wrap(self._data[key])

    def pop(self, key: Any, *default: Any) -> Any:
        value = self._data.pop(key, *default)
        self._save()
        return value

    def popitem(self) -> tuple[Any, Any]:
        item: tuple[Any, Any] = self._data.popitem()
        self._save()
        return item

    def clear(self) -> None:
        self._data.clear()
        self._save()

    def update(self, *args: Any, **kwargs: Any) -> None:
        self._merge(dict(*args, **kwargs))

    def _merge(self, incoming: dict[Any, Any]) -> None:
        prepared = {self._stored_key(key): self._incoming(val) for key, val in incoming.items()}
        self._data.update(prepared)
        self._save()

    def __or__(self, other: Any) -> dict[Any, Any]:
        merged: dict[Any, Any] = copy.deepcopy(self._data) | copy.deepcopy(_plain(other))
        return merged

    def __ror__(self, other: Any) -> dict[Any, Any]:
        merged: dict[Any, Any] = copy.deepcopy(_plain(other)) | copy.deepcopy(self._data)
        return merged

    def __ior__(self, other: Any) -> DictProxy:
        self._merge(dict(_plain(other)))
        return self


class SetProxy(_Proxy, MutableSet[Any]):
    """A ``set`` view whose mutations are persisted."""

    __slots__ = ()

    def _incoming_elements(self, values: Iterable[Any]) -> set[Any]:
        # Reuse elements already stored: a detached copy of a NaN element would
        # not match it (NaN != NaN), so add/^= would duplicate instead of match.
        return {value if value in self._data else _detach(value) for value in values}

    @classmethod
    def _from_iterable(cls, iterable: Iterable[Any]) -> set[Any]:
        # The Set ABC builds operator results (``|``, ``&``, ...) through this
        # hook; the default would call our (data, save) constructor.
        return set(iterable)

    def union(self, *others: Iterable[Any]) -> set[Any]:
        result: set[Any] = self._data.union(*others)
        return result

    def intersection(self, *others: Iterable[Any]) -> set[Any]:
        result: set[Any] = self._data.intersection(*others)
        return result

    def difference(self, *others: Iterable[Any]) -> set[Any]:
        result: set[Any] = self._data.difference(*others)
        return result

    def symmetric_difference(self, other: Iterable[Any]) -> set[Any]:
        result: set[Any] = self._data.symmetric_difference(other)
        return result

    def issubset(self, other: Iterable[Any]) -> bool:
        result: bool = self._data.issubset(other)
        return result

    def issuperset(self, other: Iterable[Any]) -> bool:
        result: bool = self._data.issuperset(other)
        return result

    def intersection_update(self, *others: Iterable[Any]) -> None:
        self._data.intersection_update(*others)
        self._save()

    def difference_update(self, *others: Iterable[Any]) -> None:
        self._data.difference_update(*others)
        self._save()

    def symmetric_difference_update(self, other: Iterable[Any]) -> None:
        self._data.symmetric_difference_update(self._incoming_elements(other))
        self._save()

    def __iter__(self) -> Iterator[Any]:
        return iter(self._data)

    def add(self, value: Any) -> None:
        self._data.add(next(iter(self._incoming_elements([value]))))
        self._save()

    def discard(self, value: Any) -> None:
        self._data.discard(value)
        self._save()

    def remove(self, value: Any) -> None:
        self._data.remove(value)
        self._save()

    def pop(self) -> Any:
        value = self._data.pop()
        self._save()
        return value

    def clear(self) -> None:
        self._data.clear()
        self._save()

    def update(self, *others: Any) -> None:
        self._data.update(self._incoming_elements(set().union(*others)))
        self._save()

    # The ignores mirror typeshed's MutableSet: in-place operators keep the
    # element type, while ``|``/``^`` may widen it, which mypy flags.
    def __ior__(self, other: AbstractSet[Any]) -> SetProxy:  # type: ignore[misc]
        self._data |= self._incoming_elements(_plain(other))
        self._save()
        return self

    def __iand__(self, other: AbstractSet[Any]) -> SetProxy:
        self._data &= _plain(other)
        self._save()
        return self

    def __isub__(self, other: AbstractSet[Any]) -> SetProxy:
        self._data -= _plain(other)
        self._save()
        return self

    def __ixor__(self, other: AbstractSet[Any]) -> SetProxy:  # type: ignore[misc]
        self._data ^= self._incoming_elements(_plain(other))
        self._save()
        return self
