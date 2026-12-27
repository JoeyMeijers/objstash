"""Stash: use Python objects, forget databases.

A persistent namespace backed by SQLite. Assign values to attributes and they
are transparently saved; read them back in a later process.

    >>> from objstash import Stash
    >>> stash = Stash("app.db")
    >>> stash.theme = "dark"
    >>> stash.setdefault("counter", 0)
    0
"""

from __future__ import annotations

from ._codecs import register_dataclass, register_type
from ._exceptions import ConflictError, StashError, StorageError, UnsupportedTypeError
from ._namespace import Namespace
from ._stash import Stash

__all__ = [
    "Stash",
    "Namespace",
    "register_type",
    "register_dataclass",
    "StashError",
    "StorageError",
    "ConflictError",
    "UnsupportedTypeError",
]
__version__ = "0.5.0"
