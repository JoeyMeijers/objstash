# ADR-0008: Optimistic concurrency for mutation-proxy saves

## Status

Accepted

## Context

A stored list, dict or set is read as a snapshot and wrapped in a proxy
(ADR-0004). Each mutation re-encodes the whole snapshot and, until 0.5.0, wrote
it with an unconditional upsert. A 0.4.0 review reproduced what that does:

- **Resurrection and corruption.** A proxy kept after `del stash.tags` wrote the
  key back. A proxy kept after `stash["a.b"] = 1` wrote `a` next to `a.b`,
  breaking the "a path is either a value or a namespace" invariant; `to_dict()`
  and `repr()` then raised.
- **Lost updates.** Four processes each doing 200 `stash.seen.add(...)` kept 213
  of 800 items. In one process, `a = stash.tags; b = stash.tags; a.append(1);
  b.append(2)` silently kept only `[2]`.
- **Rolled-back writes coming back.** A proxy mutated inside a batch that rolled
  back still held the change, and its next save persisted it.

Assignments (`stash.x = ...`) are a full replacement and keep last-write-wins
(ADR-0001). A proxy save is different: it is a read-modify-write of a value read
earlier, so an unconditional write overwrites changes the snapshot never saw.

## Decision

**A proxy save is a compare-and-swap against the row it was read from.**

- Each read of a container creates a binding that remembers the stored
  `(codec, payload)` row. A save runs
  `UPDATE ... WHERE key = ? AND codec = ? AND value = ?`. If no row matches, the
  key was deleted, replaced or changed by someone else, and the save raises
  `ConflictError` (a `StashError`) without writing. After a successful save the
  binding remembers the new row, so a series of mutations through one read
  works.
- A single `UPDATE` is atomic across connections even in autocommit mode, so no
  extra locking is needed.
- A save whose encoding equals the remembered row writes nothing. No-op
  mutations such as `discard` of a missing element cost no write and never
  conflict.
- Inside `batch()` saves are deferred: a binding registers with the store and
  is flushed when its key (or a prefix covering it) is next read or written, or
  when the transaction ends. N mutations of a held proxy cost one encode and one
  write. When a transaction or savepoint rolls back, pending bindings are marked
  stale, so their next save raises `ConflictError` rather than re-persisting
  rolled-back changes. The same applies to bindings that already flushed inside
  the rolled-back level. The store tracks those per transaction level, and a
  released savepoint hands them to the enclosing level.
- If a second read of the same key is mutated inside a batch while another
  binding for that key has already saved or queued a save, the second binding
  does not defer. It writes immediately, so its `ConflictError` is raised at
  the mutation that causes it, rather than at commit, where it would roll back
  the whole batch.
- When a binding is first queued in a transaction, the store checks once that
  its key still holds the row it was read from. If the key was reassigned or
  deleted (by anyone) since the read, the binding writes immediately instead,
  so the `ConflictError` is raised at that mutation. Otherwise it would surface
  at a later, unrelated statement or at commit. The check runs once per
  queuing, not once per mutation.
- Multi-statement assignments and deletes inside a batch use a bare internal
  savepoint (`Store.atomic`). It does not flush pending saves, and if it rolls
  back it abandons only the entries it wrote, so `stash.x = ...` in a hot loop
  does not re-encode every held proxy.
- Pending and written entries are indexed by key, so per-key checks and flushes
  take constant time however many proxies a batch holds.
- The README documents two patterns for read-modify-write under contention:
  wrap it in `batch()` (which takes the write lock up front, so no conflict is
  possible), or catch `ConflictError`, re-read and retry.

## Consequences

### Positive

- A stale proxy can no longer resurrect, overwrite or corrupt a key.
- Lost updates become explicit errors; a multi-process test runs both patterns
  and checks that no update is lost.
- Hot loops over a held proxy inside `batch()` are linear instead of quadratic
  (5000 appends: 1.28 s down to 0.01 s).

### Negative

- Behaviour change: code that mutated a stale snapshot used to "work"
  (last-write-wins) and now raises `ConflictError`.
- Each autocommit save compares the stored payload, about 15% slower for large
  values. Proxy saves outside a batch are still O(size of the value).
- Inside a batch a conflict can surface later than the mutation that caused it:
  at the next access of that key, or at commit (which then rolls the batch
  back).
- A conflicted or stale proxy keeps its unsaved change in memory; the caller has
  to re-read.

## Alternatives

- **Keep last-write-wins and only document it** — rejected: it leaves
  resurrection and tree corruption, which no documentation makes safe.
- **Update-only saves (`UPDATE ... WHERE key = ?`)** — fixes resurrection but
  not lost updates or rolled-back changes coming back.
- **Version column** — equivalent guarantees, but needs a schema migration;
  comparing the payload uses the existing schema.
- **Replay the mutation on a fresh read after a conflict** — rejected: proxies
  would have to record operations, and replaying is not always what the caller
  meant.
