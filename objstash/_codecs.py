"""Serialization layer: convert Python values to/from a JSON payload.

Stash stores every value as JSON text. JSON natively covers ``None``, ``bool``,
``int``, ``float``, ``str``, ``list`` and string-keyed ``dict``. Everything else
is handled by a *codec registry*: a value of a registered type is encoded as a
tagged object ``{"__stash__": <tag>, "data": <jsonable>}`` and reconstructed on
read.

Why a recursive transform instead of ``json.dumps(default=...)``: the standard
encoder silently corrupts several common cases — it turns tuples into lists and
coerces non-string dict keys to strings. We walk the value tree ourselves so the
round-trip is lossless and explicit, which matters more than raw speed here
(correctness > performance).

Non-finite floats (``nan``, ``inf``) are tagged too, so every payload is strict
JSON that SQLite's JSON functions and other tools accept.

Subclasses of the builtin types (``IntEnum``, ``namedtuple``, ``OrderedDict``,
``str`` subclasses...) use a codec registered for them when there is one;
otherwise they are stored as their builtin base type and read back as it.
Reconstructing them by class name would mean importing classes on read, which
is what makes ``pickle`` unsafe (ADR-0002).

This module never imports ``pickle``. Unknown types raise
:class:`UnsupportedTypeError` rather than falling back to insecure serialization.
"""

from __future__ import annotations

import base64
import datetime
import decimal
import json
import math
import pathlib
import uuid
from collections.abc import Callable
from dataclasses import dataclass, fields, is_dataclass
from typing import Any

from ._exceptions import StashError, UnsupportedTypeError

#: Key used to tag non-native types inside the JSON document.
_TAG = "__stash__"

#: Tags reserved for structural types handled directly by the walkers. Custom
#: codecs may not reuse these.
#: Non-finite floats use a namespaced tag: "float" is a plausible user tag.
_FLOAT_TAG = "objstash:float"

_STRUCTURAL_TAGS = frozenset({"tuple", "set", "map", _FLOAT_TAG})

#: Exact types the walker handles natively. Subclasses of these first look for a
#: registered codec (so ``register_type(MyIntEnum, ...)`` takes effect).
_NATIVE_TYPES = frozenset({type(None), bool, int, float, str, list, tuple, set, dict})

_CONTAINERS = (list, tuple, set, dict)


@dataclass(frozen=True)
class _TypeCodec:
    """How to encode/decode a single leaf type.

    ``encode`` must return a JSON-native value (typically ``str``); ``decode``
    is its inverse.
    """

    tag: str
    type: type
    encode: Callable[[Any], Any]
    decode: Callable[[Any], Any]


_BY_TYPE: dict[type, _TypeCodec] = {}
_BY_TAG: dict[str, _TypeCodec] = {}

#: Tags of the codecs objstash registers itself. A user codec may take one of
#: these over, so that an application which registered, say, its own
#: ``"path"`` codec before objstash had one keeps reading its data.
_BUILTIN_TAGS: set[str] = set()


def register_type(
    cls: type,
    tag: str,
    encode: Callable[[Any], Any],
    decode: Callable[[Any], Any],
) -> None:
    """Register a codec for a custom leaf type.

    Args:
        cls: The Python type to handle.
        tag: A stable, unique identifier stored in the database. Changing it
            later breaks existing data, so choose carefully.
        encode: Callable turning an instance into a JSON-native value.
        decode: Callable turning that value back into an instance.

    A tag used by one of objstash's own codecs (``"path"``, ``"timedelta"``...)
    may be taken over: the built-in codec for that tag is then removed, and its
    type is unsupported unless registered again under another tag.

    Raises:
        ValueError: If ``tag`` is empty, structural, or already registered by
            you to a different type.
    """
    if not tag:
        raise ValueError("codec tag must be non-empty")
    if tag in _STRUCTURAL_TAGS:
        raise ValueError(f"codec tag {tag!r} is reserved")
    existing = _BY_TAG.get(tag)
    if existing is not None and existing.type is not cls:
        if tag not in _BUILTIN_TAGS:
            raise ValueError(f"codec tag {tag!r} is already registered for {existing.type!r}")
        if _BY_TYPE.get(existing.type) is existing:
            del _BY_TYPE[existing.type]
    _BUILTIN_TAGS.discard(tag)
    codec = _TypeCodec(tag=tag, type=cls, encode=encode, decode=decode)
    _BY_TYPE[cls] = codec
    _BY_TAG[tag] = codec


def register_dataclass(cls: type, tag: str) -> None:
    """Register a codec for a dataclass, stored as its ``__init__`` fields.

    Prefer this over ``register_type(cls, tag, asdict, ...)``: ``asdict``
    flattens nested dataclasses into plain dicts, so they would read back as
    dicts. Here each field value is handed to the serializer as-is, so nested
    registered types (including other dataclasses) keep their type. Fields
    declared with ``init=False`` are not stored; ``__init__`` and
    ``__post_init__`` recompute them on read.

    Args:
        cls: The dataclass type (not an instance) to handle.
        tag: A stable, unique identifier stored in the database; see
            :func:`register_type`.

    Raises:
        TypeError: If ``cls`` is not a dataclass type.
        ValueError: If ``tag`` is invalid; see :func:`register_type`.
    """
    if not (isinstance(cls, type) and is_dataclass(cls)):
        raise TypeError(f"register_dataclass expects a dataclass type, got {cls!r}")
    init_names = [f.name for f in fields(cls) if f.init]

    def encode(obj: Any) -> dict[str, Any]:
        return {name: getattr(obj, name) for name in init_names}

    def decode(data: dict[str, Any]) -> Any:
        return cls(**data)

    register_type(cls, tag, encode, decode)


def _lookup_codec(value_type: type) -> _TypeCodec | None:
    """Find a codec for ``value_type``, preferring an exact type match.

    Exact match first keeps closely related types (``datetime`` vs ``date``)
    distinct; the isinstance fallback lets user subclasses reuse a base codec.
    """
    codec = _BY_TYPE.get(value_type)
    if codec is not None:
        return codec
    for registered_type, registered_codec in _BY_TYPE.items():
        if issubclass(value_type, registered_type):
            return registered_codec
    return None


def _to_jsonable(obj: Any, ancestors: frozenset[int]) -> Any:
    """Recursively convert ``obj`` into a JSON-native structure.

    ``ancestors`` holds the ``id()`` of containers currently being encoded so
    that circular references fail loudly instead of overflowing the stack.
    """
    # A mutation proxy (see _proxies) serializes as its underlying container.
    # Detected by marker to avoid importing _proxies (which imports this module).
    if getattr(obj, "__stash_proxy__", False):
        return _to_jsonable(obj._data, ancestors)

    if type(obj) not in _NATIVE_TYPES:
        codec = _lookup_codec(type(obj))
        if codec is not None:
            return _encode_with(codec, obj, ancestors)

    if isinstance(obj, float) and not math.isfinite(obj):
        return {_TAG: _FLOAT_TAG, "data": repr(float(obj))}  # "nan", "inf", "-inf"

    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj

    if isinstance(obj, _CONTAINERS):
        if id(obj) in ancestors:
            raise StashError("cannot serialize a circular reference")
        ancestors = ancestors | {id(obj)}

    if isinstance(obj, list):
        return [_to_jsonable(item, ancestors) for item in obj]
    if isinstance(obj, tuple):
        return {_TAG: "tuple", "items": [_to_jsonable(item, ancestors) for item in obj]}
    if isinstance(obj, set):
        return {_TAG: "set", "items": [_to_jsonable(item, ancestors) for item in obj]}
    if isinstance(obj, dict):
        # Plain string-keyed dicts map straight to JSON objects, unless they
        # contain our reserved tag — then we must use the explicit "map" form to
        # avoid colliding with a real codec on read.
        # Exact str only: a str subclass (a str Enum) may have a registered
        # codec, which only the "map" form can apply to keys.
        if _TAG not in obj and all(type(key) is str for key in obj):
            return {key: _to_jsonable(val, ancestors) for key, val in obj.items()}
        return {
            _TAG: "map",
            "items": [
                [_to_jsonable(key, ancestors), _to_jsonable(val, ancestors)]
                for key, val in obj.items()
            ],
        }

    raise UnsupportedTypeError(
        f"no codec registered for type {type(obj).__name__!r}; "
        f"register one with objstash.register_type(...)"
    )


def _encode_with(codec: _TypeCodec, obj: Any, ancestors: frozenset[int]) -> Any:
    """Encode ``obj`` with a registered codec."""
    try:
        encoded = codec.encode(obj)
    except StashError:
        raise
    except Exception as exc:
        message = f"codec {codec.tag!r} failed to encode a {type(obj).__name__}"
        raise _codec_error(message, exc) from exc
    # Recurse into the codec's output so it may contain other registered types
    # (e.g. a dataclass with a datetime field). Built-in codecs return
    # primitives, for which this is a no-op.
    return {_TAG: codec.tag, "data": _to_jsonable(encoded, ancestors)}


def _codec_error(message: str, exc: Exception) -> Exception:
    """Map a non-``StashError`` exception raised inside a user codec.

    A ``TypeError`` becomes :class:`UnsupportedTypeError`, which is still a
    ``TypeError``, so existing ``except TypeError`` handlers keep working;
    anything else becomes ``StashError``. (A ``StashError`` raised by a codec
    is re-raised unchanged by the callers.)
    """
    error_type = UnsupportedTypeError if isinstance(exc, TypeError) else StashError
    return error_type(f"{message}: {exc!r}")


def _from_jsonable(obj: Any) -> Any:
    """Inverse of :func:`_to_jsonable`."""
    if isinstance(obj, list):
        return [_from_jsonable(item) for item in obj]
    if isinstance(obj, dict):
        tag = obj.get(_TAG)
        if tag is None:
            return {key: _from_jsonable(val) for key, val in obj.items()}
        if tag == "tuple":
            return tuple(_from_jsonable(item) for item in obj["items"])
        if tag == "set":
            return {_from_jsonable(item) for item in obj["items"]}
        if tag == "map":
            return {_from_jsonable(key): _from_jsonable(val) for key, val in obj["items"]}
        if tag == _FLOAT_TAG:
            return float(obj["data"])
        codec = _BY_TAG.get(tag)
        if codec is None:
            raise StashError(f"unknown codec tag {tag!r}; was it registered before reading?")
        # Mirror the recursion in _to_jsonable: reconstruct nested registered
        # types before handing the data to the codec's decode.
        data = _from_jsonable(obj["data"])
        try:
            return codec.decode(data)
        except StashError:
            raise
        except Exception as exc:
            raise _codec_error(f"codec {tag!r} failed to decode its data", exc) from exc
    return obj


def encode(value: Any) -> tuple[str, str]:
    """Serialize ``value`` into a ``(codec, payload)`` pair for storage.

    ``codec`` names the top-level format (always ``"json"`` today); ``payload``
    is the JSON document.
    """
    try:
        jsonable = _to_jsonable(value, frozenset())
        # Non-finite floats are tagged above, so allow_nan=False only guards
        # against emitting non-standard JSON by mistake.
        payload = json.dumps(jsonable, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except RecursionError as exc:
        raise StashError("value is nested too deeply to store") from exc
    except ValueError as exc:
        # e.g. an int with more digits than Python will convert to text.
        raise StashError(f"value cannot be stored: {exc}") from exc
    return ("json", payload)


def decode(codec: str, payload: str) -> Any:
    """Reconstruct a value previously produced by :func:`encode`."""
    if codec != "json":
        raise StashError(f"unknown storage codec {codec!r}")
    try:
        return _from_jsonable(json.loads(payload))
    except RecursionError as exc:
        raise StashError("stored value is nested too deeply to read") from exc
    except (ValueError, TypeError, KeyError) as exc:
        # Invalid JSON, a malformed tagged object, or a codec rejecting its data:
        # the row was corrupted or written by an incompatible codec.
        raise StashError(f"stored value is corrupt or unreadable: {exc!r}") from exc


def _register_builtins() -> None:
    """Register codecs for common stdlib types not covered by JSON."""
    register_type(frozenset, "frozenset", list, frozenset)
    register_type(
        datetime.datetime, "datetime", lambda v: v.isoformat(), datetime.datetime.fromisoformat
    )
    register_type(datetime.date, "date", lambda v: v.isoformat(), datetime.date.fromisoformat)
    register_type(datetime.time, "time", lambda v: v.isoformat(), datetime.time.fromisoformat)
    register_type(decimal.Decimal, "decimal", str, decimal.Decimal)
    register_type(uuid.UUID, "uuid", str, uuid.UUID)
    register_type(
        datetime.timedelta,
        "timedelta",
        lambda v: [v.days, v.seconds, v.microseconds],
        lambda v: datetime.timedelta(days=v[0], seconds=v[1], microseconds=v[2]),
    )
    register_type(
        bytes,
        "bytes",
        lambda v: base64.b64encode(v).decode("ascii"),
        lambda v: base64.b64decode(v),
    )
    register_type(
        bytearray,
        "bytearray",
        lambda v: base64.b64encode(v).decode("ascii"),
        lambda v: bytearray(base64.b64decode(v)),
    )
    register_type(complex, "complex", lambda v: [v.real, v.imag], lambda v: complex(v[0], v[1]))
    # Concrete paths only: a PurePath may be for another OS, and reading it back
    # as this OS's Path would silently change its meaning.
    register_type(pathlib.Path, "path", str, pathlib.Path)
    _BUILTIN_TAGS.update(_BY_TAG)


_register_builtins()
