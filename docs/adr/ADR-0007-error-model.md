# ADR-0007: Error model — no backend exceptions leak

## Status

Accepted

## Context

Up to 0.2.1, failures from the storage layer reached callers as raw
`sqlite3` exceptions (`OperationalError` for a missing directory or a locked
database, `ProgrammingError` after `close()`), and a corrupted row surfaced as a
bare `json.JSONDecodeError`, `KeyError`, or `ValueError` with no hint of which
key was at fault. That contradicted two promises: SQLite is an implementation
detail, and `StashError` catches everything the library raises
(`_exceptions.py`).

## Decision

- **Storage failures raise `StorageError(StashError)`.** Every statement goes
  through one helper, `Store._run`, which executes and fetches inside a single
  `try` and re-raises `sqlite3.Error` as `StorageError` naming the database
  path, chaining the original as `__cause__`. Opening the database is wrapped
  the same way; a file that turns out not to be a database is closed before the
  error propagates.
- **A closed stash fails explicitly.** `close()` sets a flag; later operations
  raise `StorageError("... is closed")` instead of relying on SQLite's
  `ProgrammingError`. Closing twice stays harmless.
- **Unreadable rows raise `StashError` naming the key.** `decode` converts
  `ValueError`/`TypeError`/`KeyError` from parsing into `StashError`; the
  namespace layer adds the key. (Amended in 0.5.0: an exception from a
  registered codec's `encode` or `decode` is mapped into the hierarchy, naming
  the codec tag, with the original as `__cause__`. A `TypeError` becomes
  `UnsupportedTypeError`, which keeps `except TypeError` working. A
  `StashError` passes through unchanged. Anything else becomes `StashError`. Before, an `AttributeError` from
  a codec escaped the "everything is a `StashError`" contract. Values too deep
  to encode or decode (`RecursionError`), ints too large to convert to text, and
  strings with lone surrogates also raise `StashError`.)
- **Conflicts raise `ConflictError`** (added in 0.5.0, ADR-0008): a mutation
  proxy whose stored value changed since it was read.
- **User code is never wrapped.** Exceptions raised inside a `batch()` block
  pass through untouched (the transaction still rolls back).

`StorageError` deliberately does not also subclass `sqlite3.Error`, unlike
`UnsupportedTypeError`, which subclasses `TypeError`. `TypeError` is a
language-level category users already catch; `sqlite3.Error` is the backend
detail this change exists to hide.

## Consequences

### Positive

- `except StashError` really covers the library.
- Errors name the database path or the key, which makes them actionable.
- Swapping or extending the backend no longer changes the exceptions callers see.

### Negative

- Breaking for callers that caught `sqlite3.Error` or `json.JSONDecodeError`;
  released as 0.3.0 with a changelog note. The original exception stays
  available via `__cause__`.

## Alternatives

- **`StorageError` subclassing `sqlite3.Error` for compatibility** — rejected:
  it keeps the backend in the public contract and would still not match
  handlers for the specific subclasses (`OperationalError`).
- **Wrap per call site** — rejected: a single choke point (`_run`) cannot be
  forgotten when a new query is added.
