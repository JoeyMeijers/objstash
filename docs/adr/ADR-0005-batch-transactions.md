# ADR-0005: Batch writes via explicit transactions

## Status

Accepted

## Context

By default every assignment autocommits (ADR-0001), which is convenient but has
two costs for bulk work:

- **Throughput** — a tight loop (`for i in range(10_000): stash[...] = i`, or many
  proxy mutations) pays a commit per write.
- **Atomicity** — a multi-write update that fails partway leaves the store in a
  half-written state.

We want an opt-in way to group writes into one atomic, single-commit unit
without abandoning the zero-ceremony default.

## Decision

**Add `stash.batch()`, a context manager that runs its block inside one explicit
SQLite transaction.**

- On entry it issues `BEGIN IMMEDIATE`; on clean exit `COMMIT`; on any
  exception `ROLLBACK`. (Amended in 0.2.1: a plain deferred `BEGIN` starts as a
  read transaction and fails immediately with `database is locked` when another
  connection writes before it upgrades to a writer; SQLite does not retry that
  case. `IMMEDIATE` takes the write lock on entry, so cross-process batches wait
  on the busy timeout and read-modify-write blocks such as `stash.n += 1` are
  atomic across connections, not just across threads.) All writes in the block — including mutation-proxy re-saves —
  land in that single transaction.
- **Reentrant**: nested `batch()` calls run inside the outer transaction and
  only the outermost commits. (Amended in 0.5.0: originally a depth counter, so
  an exception caught between an inner and the outer batch still committed the
  failed inner block. Nested levels are now `SAVEPOINT`s: an exception leaving
  an inner batch rolls back just that batch, and an uncaught one still rolls
  back everything as it propagates.)
- **Failure handling** (added in 0.5.0): if the final flush or `COMMIT` fails,
  the transaction is rolled back before the error propagates, so the next batch
  does not fail with "cannot start a transaction within a transaction". If the
  stash is closed inside a batch, the rollback is skipped (closing already
  discarded the transaction), so the caller's original exception is not masked.
- **asyncio** (added in 0.5.0): the `RLock` is reentrant on the event-loop
  thread, so a second task writing while a batch awaited used to join, and roll
  back with, that batch. The store records the task that opened the batch and
  raises `StashError` on access from any other task. Do not `await` inside
  `batch()`.
- **Locking**: a transaction is global to the shared connection, so the
  connection lock is held for the batch's entire duration. The lock was changed
  from `Lock` to `RLock` so the batching thread can still call the per-operation
  methods (which re-acquire it) without deadlocking; other threads block until
  the batch finishes.

## Consequences

### Positive

- One commit per batch instead of one per write — materially faster for bulk
  loads and proxy-heavy loops.
- All-or-nothing semantics: a failed block leaves the store unchanged.
- Read-your-writes holds within the block (same connection).
- A separate connection/process does not observe the batch until it commits
  (regression-tested), preserving isolation.

### Negative

- The lock is held across user code inside the block, so other threads writing
  to the same `Stash` wait. This serializes concurrent batches (no lost
  updates) at the cost of parallelism — acceptable for local app state.
- A long-running or blocking operation inside `batch()` stalls other writers,
  including other processes (the write lock is held from entry, even for a
  read-only batch); callers should keep batches short.
- Proxy saves are deferred inside a batch (ADR-0008), so a held proxy is
  encoded once per batch; re-reading the key each time (`stash.big.append(x)`
  in a loop) still flushes and re-encodes on every read.

## Alternatives

- **A connection (or thread-local connection) per thread** — would allow truly
  concurrent transactions but adds connection-pool complexity and cross-thread
  visibility questions; deferred until there is a server-style use case.
- **Autocommit-only, document manual SQL for bulk** — rejected: leaks the
  database abstraction the project is built to hide.
- **Depth counter for nested batches** (the original choice) — superseded in
  0.5.0: it cannot roll back an inner block whose exception the caller catches.
- **Mark the transaction doomed when an inner batch fails** — rejected in favour
  of savepoints: it would force the whole batch to fail even when the caller
  handled the inner error deliberately.
