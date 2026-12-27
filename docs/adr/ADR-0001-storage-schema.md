# ADR-0001: Storage schema, durability, and concurrency model

## Status

Accepted

## Context

Stash persists a Python namespace to local disk. We need a storage layout that
supports automatic persistence on assignment, future nested namespaces
(`stash.settings.theme`), human inspection of the data, and safe concurrent
access from threads and multiple processes — without turning into an ORM.

## Decision

**Single key/value table with dotted-path keys.**

```sql
CREATE TABLE stash (key TEXT PRIMARY KEY, value, codec TEXT NOT NULL)
```

- `key` is the full path. Phase 1 uses flat keys; nested namespaces will use
  `.` as a separator (`settings.theme`), so `.` is reserved in keys from day
  one. Namespaces become prefix scans over a key range
  (`WHERE key >= 'settings.' AND key < 'settings/'`; see *Prefix scans* below).
- `value` is declared with no type to keep SQLite's NONE affinity. We bind the
  JSON payload as a string, so it is stored with TEXT storage class and the
  database stays directly readable with the `sqlite3` CLI.
- `codec` names the top-level serialization (`"json"` today) so we can add
  alternative encodings later without a migration.

**Prefix scans (amended in 0.2.1):** prefix queries were originally written
with `LIKE ... ESCAPE`. That was wrong on two counts: SQLite's `LIKE` is
case-insensitive for ASCII, so `Settings.` matched (and `del`/assignment
deleted) `settings.*`; and `LIKE` with `ESCAPE` cannot use the primary-key
index, so every namespace operation scanned the whole table. Prefix queries now
use a half-open range `key >= prefix AND key < successor(prefix)`, where the
successor increments the prefix's last code point (skipping the UTF-16
surrogate block). The BINARY collation compares UTF-8 bytes, whose order matches
code-point order, so the range is exact, case-sensitive, and index-backed.

**Durability:** the connection runs in autocommit mode (`isolation_level=None`)
with `PRAGMA journal_mode=WAL` and `PRAGMA synchronous=NORMAL`. Each assignment
commits immediately, satisfying the "no explicit save" promise.

**Concurrency:** WAL allows many concurrent readers with a single writer. Reads
are read-through (every access queries SQLite) so processes observe each other's
writes without cache-invalidation logic; the conflict policy for assignments is
last-write-wins. (Amended in 0.5.0: mutation-proxy saves are compare-and-swap
instead and raise `ConflictError` on a stale snapshot; see ADR-0008.)
An assignment that touches several rows (replacing a namespace, or clearing an
ancestor scalar) runs in one transaction, and the value is encoded before any
row is deleted, so a failed or concurrent assignment never leaves a path
half-replaced.
A process-wide `threading.RLock` (reentrant since ADR-0005) guards the shared
connection (`check_same_thread=False`) for thread safety. The connection is
bound to the process that opened it: using it after `fork()` raises
`StorageError` (SQLite forbids sharing a connection across fork), and it is
closed by a finalizer when the `Stash` is garbage collected. The busy timeout
(default 5 s) is configurable with `Stash(path, timeout=...)`.

## Consequences

### Positive

- One table; nesting, deletion, and namespace clears are simple key/prefix ops.
- Database is inspectable and debuggable with standard SQLite tooling.
- Autocommit + WAL gives durability and multi-reader concurrency for free.
- `codec` column leaves room for future encodings without schema migration.

### Negative

- `synchronous=NORMAL` can lose the most recent commit(s) on OS/power loss
  (not on process crash). Acceptable for local app state; revisit if Stash is
  ever used for data that must survive power failure.
- Read-through reads hit SQLite on every access. Fine for local files. Inside
  `batch()`, proxy saves are deferred and coalesced (ADR-0008).
- A single locked connection serializes operations within a process. Adequate
  for the target use case (local app/script state), not high-throughput servers.

## Alternatives

- **Nested tables per namespace** — rejected: more complex, no real benefit over
  prefix scans for our access patterns.
- **`shelve` / `dbm`** — rejected: no concurrent access story, pickle-based,
  not inspectable.
- **One JSON file** — rejected: no atomic per-key writes, poor concurrency,
  rewrites the whole document on every change.
