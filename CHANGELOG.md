# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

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

[Unreleased]: https://github.com/JoeyMeijers/objstash/compare/v0.4.0...HEAD
[0.4.0]: https://github.com/JoeyMeijers/objstash/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/JoeyMeijers/objstash/compare/v0.2.1...v0.3.0
[0.2.1]: https://github.com/JoeyMeijers/objstash/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/JoeyMeijers/objstash/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/JoeyMeijers/objstash/releases/tag/v0.1.0
