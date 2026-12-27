# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.5.0] - 2026-12-27

### Added

- `ConflictError` (a `StashError`): raised when a mutated list/dict/set changed
  in storage since it was read, instead of overwriting the change (ADR-0008).
- `Stash(path, timeout=...)`: seconds to wait for another writer's lock
  (default 5).
- Built-in codecs for `frozenset`, `timedelta`, `bytearray`, `complex` and
  `pathlib.Path`.
- Inside `batch()`, mutations of a held proxy are saved once at the end
  instead of on every change: 5000 appends went from 1.28 s to 0.01 s.

### Fixed

- A proxy kept after its key was deleted or replaced wrote the key back. If the
  key had become a namespace in the meantime, this left the database in a state
  where `to_dict()`, `repr()` and `==` raised.
- Nested `batch()`: an exception caught between an inner and the outer batch no
  longer commits the failed inner block. Nested batches are savepoints.
- A failed `COMMIT` left the transaction open, so the next batch failed. It is
  now rolled back.
- Closing a stash inside a batch masked the block's original exception.
- Under asyncio, a task writing while another task's batch was suspended at an
  `await` was swept into (and rolled back with) that batch. It now raises
  `StashError`.
- Lost updates: concurrent mutations of the same container (other processes,
  or two reads in one process) silently dropped all but one. They now raise
  `ConflictError`.
- A proxy of another key stored inside a container (`a.extend(stash.b)`,
  `cfg["k"] = stash.d`, `stash.setdefault("b", stash.a)`) kept writing to its
  original key.
- An unserializable value put into a proxy left it in the container, so every
  later mutation failed too. Values are now validated before the container
  changes.
- A proxy mutated inside a rolled-back batch re-persisted the rolled-back
  change on its next save. It now raises `ConflictError`.
- Lists inside tuples were not proxied, so their mutations were not saved.
- Slices, `copy()`, `+`, `*` and `|` shared nested containers with the stored
  snapshot, so changes made through them leaked into the next save. They are
  now deep copies.
- No-op mutations (such as `discard` of a missing element) no longer write.
- `ResourceWarning: unclosed database` when a stash was garbage collected
  without `close()`.
- A codec registered for a subclass of a builtin type (e.g. an `IntEnum`) was
  ignored.
- `nan`/`inf` were written as non-standard JSON that SQLite's JSON functions
  reject. Existing rows still read.
- Errors that escaped `StashError`: lone surrogates (`UnicodeEncodeError`), huge
  ints (`ValueError`), deep nesting (`RecursionError`), and exceptions raised by
  a codec.
- Error messages referred to `stash.register_type` instead of
  `objstash.register_type`.

### Changed

- **Breaking:** mutating a stale snapshot raises `ConflictError` instead of
  overwriting (last-write-wins still applies to assignments).
- **Breaking:** assigning or deleting an attribute that collides with a method
  (`stash.keys = 5`) raises `AttributeError`. It used to be stored silently and
  could never be read back by attribute. Use item access.
- **Breaking:** using a `Stash` in a child process after `fork()` raises
  `StorageError`; open a new one in the child.
- The new built-in codec tags (`frozenset`, `timedelta`, `bytearray`,
  `complex`, `path`) do not clash with codecs you already registered: a codec
  you register under one of them replaces the built-in one, so, for example,
  `register_type(frozenset, "frozenset", ...)` keeps working. `nan`/`inf` use
  the namespaced tag `objstash:float`.
- Values put into a proxy are copied in their stored form, so later changes to
  the caller's object are no longer persisted by accident. As with any read,
  an unregistered builtin subclass (`IntEnum`, `namedtuple`, `OrderedDict`)
  becomes its base type inside the container immediately, not only after a
  re-read. `setdefault` returns a scalar default unchanged. Putting a nested
  proxy back into its own container (`d["k"] = d["k"]`) keeps it connected.
- Calling a `Namespace` (e.g. a misspelled method) raises a `TypeError` that
  names the path.
- Exceptions raised inside a registered codec now arrive in the library's
  hierarchy, with the original as `__cause__`. A `TypeError` becomes
  `UnsupportedTypeError`, so it is still a `TypeError`. A `StashError` passes
  through. Anything else becomes `StashError`. Code that caught a codec's own
  exception type should catch `StashError`.

## [0.4.0] - 2026-10-24

### Added

- `register_dataclass(cls, tag)` registers a dataclass in one line. Unlike the
  previously documented `register_type(cls, tag, asdict, ...)` recipe, nested
  dataclasses keep their type and `field(init=False)` fields are supported.

## [0.3.0] - 2026-10-15

### Added

- `StorageError` (a `StashError`) for failures of the underlying database.
- Stored lists, dicts and sets now implement `collections.abc.MutableSequence`,
  `MutableMapping` and `MutableSet`, adding `index`/`count`, the set operators
  (`|`, `&`, `-`, `^`, comparisons), `union`/`intersection`/... and their
  `*_update` variants, and `dict` `|`. `.copy()`, `copy.copy()` and
  `copy.deepcopy()` return plain containers.
- `Stash(path)` accepts any `os.PathLike`, such as `pathlib.Path`, in its type
  signature (it already worked at runtime).

### Fixed

- `copy.deepcopy()` of a stored container returned a proxy whose changes were
  not saved; instead, mutating it wrote the original snapshot back to the key,
  overwriting any newer value. It now returns a plain container.
- `stash.a |= stash.b` (two stored sets) raised `TypeError`.

### Changed

- **Breaking:** database failures now raise `StorageError` instead of raw
  `sqlite3` exceptions. Code catching `sqlite3.Error` should catch
  `StorageError` (or `StashError`); the original error is chained as
  `__cause__`. Using a stash after `close()` raises `StorageError`.
- **Breaking:** `values()` and `items()` of a stored dict return views (like
  `dict`) instead of lists, so they can no longer be indexed. Values reached through them are still persisted on mutation.
- **Breaking:** a stored value that cannot be decoded raises `StashError` naming
  the key, instead of a raw `json.JSONDecodeError`, `KeyError`, or `ValueError`.
- `to_dict()` (and therefore `repr()` of a namespace) reads the whole subtree
  in one query instead of one query per child.
- Assigning a value identical to what is already stored writes nothing. In
  particular `stash.tags += [x]` now commits once instead of twice.

## [0.2.1] - 2026-10-15

### Fixed

- Namespace lookups were case-insensitive: with `stash.settings.theme` stored,
  `"Settings" in stash` was true and `stash.Settings = 1` or `del stash.Settings`
  deleted `settings.theme`. Prefix queries are now exact and case-sensitive,
  and they use the primary-key index instead of scanning the whole table.
- Assigning a value that cannot be serialized (`stash.cfg = object()`) deleted
  the existing value or namespace before raising. The value is now encoded
  first, and replacing a path happens in a single transaction.
- `batch()` blocks on separate connections (other processes, or other `Stash`
  objects on the same file) failed with `database is locked` instead of waiting
  their turn. Batches now take the write lock on entry, so read-modify-write
  blocks like `stash.counter += 1` are atomic across processes.

## [0.2.0] - 2026-06-28

First release published to PyPI, under the distribution name `objstash`
(`pip install objstash`, `from objstash import Stash`). The `stash` name was
already taken on PyPI; the import package is `objstash`, the class is still
`Stash`.

### Changed

- Renamed the import package from `stash` to `objstash`. The public class and
  API are unchanged: `from objstash import Stash`.
- Deleting a missing key via attribute access (`del stash.x`) is now a no-op
  instead of raising `AttributeError`, matching the forgiving behavior of
  attribute reads. Item access stays strict: `del stash["x"]` still raises
  `KeyError`. The rule is now consistent — attribute access is forgiving, item
  access is strict.

## [0.1.0] - 2026-06-28

Initial release.

### Added

- Persistent namespace backed by SQLite with attribute and item access
  (`stash.theme = "dark"`, `stash["theme"]`). Values persist automatically on
  assignment — no explicit save.
- Nested namespaces created on demand by assignment
  (`stash.settings.theme = "dark"`), with auto-vivifying attribute reads and
  strict item access. See [ADR-0003](docs/adr/ADR-0003-nested-namespaces.md).
- Transparent mutation persistence for stored `list`, `dict`, and `set` values
  (`stash.tags.append(...)`), including arbitrary nesting. See
  [ADR-0004](docs/adr/ADR-0004-mutation-proxies.md).
- JSON serialization with an extensible codec registry (`register_type`).
  Built-in lossless support for `datetime`, `date`, `time`, `Decimal`, `UUID`,
  `bytes`, plus tuples, sets, and non-string dict keys. No `pickle`, so the
  database is safe to load and human-inspectable. See
  [ADR-0002](docs/adr/ADR-0002-serialization-codecs.md).
- Atomic, reentrant `batch()` transactions that coalesce writes into a single
  commit and roll back on error. See
  [ADR-0005](docs/adr/ADR-0005-batch-transactions.md).
- `clear()` to wipe a stash or a namespace subtree, and `checkpoint()` to fold
  the write-ahead log into the database file.
- WAL-mode storage with autocommit for durable writes and concurrent
  many-reader/single-writer access. See
  [ADR-0001](docs/adr/ADR-0001-storage-schema.md).
- Fully type-hinted (`py.typed`), with zero runtime dependencies.

[Unreleased]: https://github.com/JoeyMeijers/objstash/compare/v0.5.0...HEAD
[0.5.0]: https://github.com/JoeyMeijers/objstash/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/JoeyMeijers/objstash/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/JoeyMeijers/objstash/compare/v0.2.1...v0.3.0
[0.2.1]: https://github.com/JoeyMeijers/objstash/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/JoeyMeijers/objstash/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/JoeyMeijers/objstash/releases/tag/v0.1.0
