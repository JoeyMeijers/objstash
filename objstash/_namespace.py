"""Nested namespaces over the flat key/value store.

Keys are dotted paths: ``stash.settings.theme = "dark"`` stores the value under
``"settings.theme"``. A *namespace* is any path that has descendants but no
scalar of its own; reading it yields a :class:`Namespace` bound to that prefix.

:class:`_Node` holds the behaviour shared by the root :class:`~objstash.Stash` and
nested :class:`Namespace` objects. The two differ only in how a child key is
formed (the root has an empty prefix) and in lifecycle (the root owns the
database connection).

Read semantics:

* **Attribute access auto-vivifies.** ``node.unknown`` returns an empty
  ``Namespace`` rather than raising, so assignment chains like
  ``stash.window.width = 1200`` create sections on demand.
* **Item access is strict.** ``node["unknown"]`` raises ``KeyError``.
* **Membership is exact.** ``"settings" in node`` is true only when a scalar or
  a descendant actually exists.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from ._codecs import decode, encode
from ._exceptions import ConflictError, StashError
from ._proxies import wrap
from ._store import Store


def _check_key(key: str) -> str:
    """Validate a key used through item access and return it unchanged.

    Dotted keys are allowed and address nested paths
    (``node["a.b"]`` == ``node.a.b``), but empty path segments are rejected.
    """
    if not isinstance(key, str):
        raise TypeError(f"Stash keys must be str, not {type(key).__name__}")
    if not key:
        raise ValueError("Stash key must be non-empty")
    if "" in key.split("."):
        raise ValueError(f"key {key!r} has an empty path segment")
    return key


def _decode_at(key: str, row: tuple[str, str]) -> Any:
    """Decode a stored row, naming ``key`` in the error if it is unreadable."""
    try:
        return decode(*row)
    except StashError as exc:
        raise StashError(f"cannot read key {key!r}: {exc}") from exc


class _Binding:
    """Ties a decoded container to the stored row it was read from.

    Mutation proxies call :meth:`save` after every change. The save is a
    compare-and-swap against the row as it was read (or last written by this
    binding): if the key was deleted, replaced, or changed by another reader in
    the meantime, it raises :class:`ConflictError` instead of resurrecting or
    overwriting it (ADR-0004). Inside ``batch()`` the save is deferred, so N
    mutations cost one encode.
    """

    __slots__ = ("_store", "key", "_value", "_row", "_stale")

    def __init__(self, store: Store, key: str, value: Any, row: tuple[str, str]) -> None:
        self._store = store
        self.key = key
        self._value = value
        self._row = row
        self._stale = False

    def save(self) -> None:
        if self._stale:
            raise self._conflict("its earlier change could not be saved or was rolled back")
        if not self._store.defer(self):
            self.flush()

    def flush(self) -> None:
        row = encode(self._value)
        if row == self._row:
            return  # no-op mutation (e.g. discard of a missing element)
        if not self._store.replace(self.key, self._row, row):
            # A set's payload order depends on the writing process's hash seed,
            # so an unchanged set can re-encode differently. Only compared on
            # this (rare) path: if nothing changed, there is nothing to save.
            if _decode_at(self.key, self._row) == self._value:
                return
            raise self._conflict("it was deleted, replaced, or changed since it was read")
        self._row = row
        self._store.written(self)

    def expected_row(self) -> tuple[str, str]:
        return self._row

    def abandon(self) -> None:
        # The in-memory value now holds changes the database no longer has.
        self._stale = True

    def _conflict(self, reason: str) -> ConflictError:
        return ConflictError(
            f"cannot save key {self.key!r}: {reason}. Read it again and repeat the change; "
            "mutate a key through a single read, and use stash.batch() around "
            "read-modify-write that other processes must not interleave"
        )


class _Node:
    """Behaviour shared by the root stash and nested namespaces."""

    # Set via object.__setattr__ in subclasses so they bypass our __setattr__.
    _store: Store
    _prefix: str

    def _key(self, name: str) -> str:
        """Return the full storage key for a child ``name`` of this node."""
        return f"{self._prefix}.{name}" if self._prefix else name

    @property
    def _scan(self) -> str:
        """Prefix that matches this node's descendants (``""`` for the root)."""
        return f"{self._prefix}." if self._prefix else ""

    # -- core operations (shared by attribute and item access) --------------

    def _resolve(self, key: str) -> Any:
        """Return the value at ``key``, or a (possibly empty) child namespace."""
        row = self._store.get(key)
        if row is not None:
            return self._wrap_row(key, row)
        return Namespace(self._store, key)

    def _wrap_row(self, key: str, row: tuple[str, str]) -> Any:
        """Decode a stored row; wrap containers so in-place mutations persist to ``key``."""
        value = _decode_at(key, row)
        if not isinstance(value, (list, dict, set, tuple)):
            return value
        return wrap(value, _Binding(self._store, key, value, row).save)

    def _assign(self, key: str, value: Any) -> None:
        """Store ``value`` at ``key``, replacing any namespace or ancestor scalar.

        Assigning a scalar where a namespace lived clears the old subtree;
        assigning into a path clears any scalar sitting on an ancestor, so a
        path is unambiguously either a value or a namespace.

        Encoding happens before anything is deleted, so an unserializable value
        leaves the old data intact; the deletes and the write share a single
        transaction, so other readers never observe the path half-replaced.

        If ``key`` already holds exactly this payload, nothing is written. This
        makes ``stash.tags += [x]`` cost one write: the proxy's ``__iadd__``
        saves, then Python reassigns the same value. A stored value row implies
        no descendants or ancestor scalars exist, so there is nothing to clear.
        """
        self._assign_row(key, encode(value))

    def _assign_row(self, key: str, row: tuple[str, str]) -> None:
        """Store an already encoded ``(codec, payload)`` row; see :meth:`_assign`."""
        if self._store.get(key) == row:
            return
        parts = key.split(".")
        with self._store.atomic():
            self._store.delete_prefix(key + ".")
            for depth in range(1, len(parts)):
                self._store.delete(".".join(parts[:depth]))
            self._store.put(key, *row)

    def _delete(self, key: str) -> bool:
        """Delete the scalar and/or subtree at ``key``; return whether anything went."""
        with self._store.atomic():
            removed_scalar = self._store.delete(key)
            removed_children = self._store.delete_prefix(key + ".")
        return removed_scalar or removed_children > 0

    def _exists(self, key: str) -> bool:
        return self._store.get(key) is not None or self._store.has_prefix(key + ".")

    # -- attribute access ---------------------------------------------------

    def __getattr__(self, name: str) -> Any:
        # Only invoked when normal lookup fails (i.e. not for real methods/attrs).
        if name.startswith("_"):
            raise AttributeError(name)
        return self._resolve(self._key(name))

    def _check_method_name(self, name: str) -> None:
        """Reject attribute names that collide with a method.

        ``node.keys = 5`` would be stored, but ``node.keys`` keeps returning the
        method, so the value could never be read back by attribute. Point at
        item access instead of storing it silently.
        """
        if hasattr(type(self), name):
            raise AttributeError(
                f"{name!r} is a {type(self).__name__} method; use item access for this key: "
                f"[{name!r}]"
            )

    def __setattr__(self, name: str, value: Any) -> None:
        if name.startswith("_"):
            # Private names are plain in-memory instance attributes (handy for
            # subclasses); they are never stored.
            object.__setattr__(self, name, value)
            return
        self._check_method_name(name)
        self._assign(self._key(name), value)

    def __delattr__(self, name: str) -> None:
        if name.startswith("_"):
            object.__delattr__(self, name)
            return
        self._check_method_name(name)
        # Forgiving, like attribute reads: deleting an absent key is a no-op.
        # Use item access (``del node["x"]``) if you want a strict KeyError.
        self._delete(self._key(name))

    # -- item access (strict; dotted keys address nested paths) -------------

    def __getitem__(self, key: str) -> Any:
        full = self._key(_check_key(key))
        row = self._store.get(full)
        if row is not None:
            return self._wrap_row(full, row)
        if self._store.has_prefix(full + "."):
            return Namespace(self._store, full)
        raise KeyError(key)

    def __setitem__(self, key: str, value: Any) -> None:
        self._assign(self._key(_check_key(key)), value)

    def __delitem__(self, key: str) -> None:
        if not self._delete(self._key(_check_key(key))):
            raise KeyError(key)

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and self._exists(self._key(key))

    # -- dict-like helpers --------------------------------------------------

    def get(self, key: str, default: Any = None) -> Any:
        """Return the value or namespace at ``key``, or ``default`` if absent."""
        full = self._key(_check_key(key))
        row = self._store.get(full)
        if row is not None:
            return self._wrap_row(full, row)
        if self._store.has_prefix(full + "."):
            return Namespace(self._store, full)
        return default

    def setdefault(self, key: str, default: Any) -> Any:
        """Return the existing value at ``key`` or store and return ``default``.

        A stored container ``default`` is returned as a fresh read of what was
        saved, not as ``default`` itself, so mutating the result never touches
        the caller's object (or, if ``default`` was another key's proxy, that
        other key). Any other ``default`` is returned unchanged, keeping its
        exact type (an ``IntEnum`` member stays one).
        """
        full = self._key(_check_key(key))
        row = self._store.get(full)
        if row is not None:
            return self._wrap_row(full, row)
        if self._store.has_prefix(full + "."):
            return Namespace(self._store, full)
        row = encode(default)
        self._assign_row(full, row)
        if not isinstance(default, (list, dict, set, tuple)) and not getattr(
            default, "__stash_proxy__", False
        ):
            return default
        return self._wrap_row(full, row)

    def clear(self) -> None:
        """Delete everything under this node.

        On the root :class:`~objstash.Stash` this wipes the whole store; on a
        namespace it removes only that subtree.
        """
        self._store.delete_prefix(self._scan)

    def keys(self) -> list[str]:
        """Return the immediate child names of this node, sorted."""
        names: list[str] = []
        seen: set[str] = set()
        start = len(self._scan)
        for full in self._store.keys_with_prefix(self._scan):
            segment = full[start:].split(".", 1)[0]
            if segment not in seen:
                seen.add(segment)
                names.append(segment)
        names.sort()
        return names

    def to_dict(self) -> dict[str, Any]:
        """Return this node's subtree as a plain nested dictionary (no proxies)."""
        start = len(self._scan)
        rows = [
            (full[start:].split("."), _decode_at(full, (codec, payload)))
            for full, codec, payload in self._store.items_with_prefix(self._scan)
        ]
        # Sorting by path segments (not by the raw key) yields the same order
        # as keys() at every level: "a" sorts before "a-b", but "a.x" does not.
        rows.sort(key=lambda row: row[0])
        result: dict[str, Any] = {}
        for path, value in rows:
            parent = result
            for segment in path[:-1]:
                parent = parent.setdefault(segment, {})
            parent[path[-1]] = value
        return result

    def __iter__(self) -> Iterator[str]:
        return iter(self.keys())

    def __len__(self) -> int:
        return len(self.keys())

    def __bool__(self) -> bool:
        return self._store.has_prefix(self._scan)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _Node):
            return self.to_dict() == other.to_dict()
        if isinstance(other, dict):
            return self.to_dict() == other
        return NotImplemented

    # Defining __eq__ without __hash__ makes instances unhashable, which is
    # correct: a namespace is a mutable view, like a dict.


class Namespace(_Node):
    """A nested view bound to a key prefix (e.g. ``settings`` or ``a.b``)."""

    def __init__(self, store: Store, prefix: str) -> None:
        object.__setattr__(self, "_store", store)
        object.__setattr__(self, "_prefix", prefix)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        # Reached when a method name is misspelled or called on the wrong node
        # (``stash.settings.batch()``): attribute reads auto-vivify, so the
        # typo yields an empty Namespace. Say so instead of "not callable".
        raise TypeError(
            f"no method or callable value at {self._prefix!r}: a Namespace is not callable "
            "(misspelled method, or a method that only exists on the root Stash?)"
        )

    def __repr__(self) -> str:
        return f"Namespace({self._prefix!r}, {self.to_dict()!r})"
