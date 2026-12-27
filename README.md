# objstash

> Use Python objects. Forget databases.

[![PyPI](https://img.shields.io/pypi/v/objstash)](https://pypi.org/project/objstash/)
[![Python](https://img.shields.io/pypi/pyversions/objstash)](https://pypi.org/project/objstash/)
[![License: MIT](https://img.shields.io/pypi/l/objstash)](LICENSE)

objstash is a persistent namespace backed by SQLite (the `Stash` class). Assign
values to attributes and they are transparently saved — no SQL, no schemas, no
explicit commit, no serialization boilerplate. Read them back in a later run of
your program.

```python
from objstash import Stash

stash = Stash("app.db")

stash.theme = "dark"
stash.setdefault("counter", 0)
stash.counter += 1
```

Run it again tomorrow and `stash.counter` keeps counting.

## Install

```bash
pip install objstash
```

Or with uv:

```bash
uv add objstash
```

Zero runtime dependencies — only the Python standard library. For the latest
unreleased `main`, install from GitHub:
`pip install git+https://github.com/JoeyMeijers/objstash.git`.

**Developing this repo**

```bash
git clone https://github.com/JoeyMeijers/objstash.git
cd objstash
uv sync          # creates the venv and installs dev dependencies
uv run pytest    # run the tests
```

## Usage

```python
from datetime import datetime
from objstash import Stash

stash = Stash("app.db")  # a str or pathlib.Path

# Scalars, lists, dicts, and many stdlib types persist on assignment.
stash.theme = "dark"
stash.recent = ["a", "b", "c"]
stash.last_login = datetime.now()

# Read it back (this process or a future one).
stash.theme            # "dark"

# Dict-like helpers.
stash.get("missing", default=0)     # 0
stash.setdefault("counter", 0)      # 0 (and stores it)
"theme" in stash                    # True
list(stash.keys())                  # ['last_login', 'recent', 'theme']

# Item access is the escape hatch for keys that aren't valid identifiers
# or that collide with a method name (get, keys, setdefault, clear, to_dict,
# batch, checkpoint, close). Assigning such a name as an attribute raises.
stash["get"] = 5                    # stored under "get"; read via stash["get"]
stash.get = 5                       # AttributeError: use item access
```

Names starting with `_` are ordinary in-memory attributes and are never stored
(`stash._cache = {}` is handy in subclasses); use `stash["_name"]` to store one.

### Nested namespaces

Assign through a dotted path and the section is created for you:

```python
stash.settings.theme = "dark"
stash.window.width = 1200
stash.window.height = 800

stash.window.width                  # 1200
stash.window.to_dict()              # {'width': 1200, 'height': 800}
stash.window == {"width": 1200, "height": 800}   # True

del stash.window                    # removes the whole subtree
```

Reading and existence semantics:

```python
# Attribute reads auto-vivify, so chains can create sections. A missing
# attribute returns an empty (falsy) namespace rather than raising:
bool(stash.does_not_exist)          # False

# Use `in` for an exact existence check (hasattr is always true here, and
# getattr(stash, "missing", 42) returns an empty namespace, not 42):
"settings" in stash                 # True only if a value/subtree exists

# Item access is strict and supports dotted paths:
stash["settings.theme"]             # "dark"  (same as stash.settings.theme)
stash["missing"]                    # raises KeyError
```

### Mutating containers persists automatically

Stored lists, dicts, and sets are mutated in place and saved — no reassignment,
unlike `shelve`:

```python
stash.tags = []
stash.tags.append("admin")          # persisted
stash.tags.sort()                   # persisted

stash.config = {"theme": "dark"}
stash.config["lang"] = "en"         # persisted

# Nesting works to any depth — the whole value is rewritten on change:
stash.cfg = {"users": [{"name": "a"}]}
stash.cfg["users"][0]["name"] = "b"
stash.cfg["users"].append({"name": "c"})
```

Proxies behave like the underlying container (`==`, iteration, `len`, `in`,
slicing, `index`/`count`, set operators, dict views) and are registered as
`collections.abc.MutableSequence`, `MutableMapping`, and `MutableSet`. They are
not `list`/`dict`/`set` instances, though: when you need a plain container (for
`json.dumps`, say), take a copy. `.copy()`, `copy.copy()`, `copy.deepcopy()`,
slices, `+` and `|` all return plain, detached (deep) copies. Values you put
*into* a proxy are copied too, so changing your object afterwards does not
change what is stored.

A stored **dict value** uses item access (`stash.config["lang"]`), while a
**namespace** uses attribute access (`stash.settings.lang`).

**Snapshots and conflicts.** A read is a point-in-time snapshot. Saving a
mutation only succeeds if the stored value is still the one you read. If the
key was deleted, replaced, or changed by another read (in this process or
another one) in the meantime, the mutation raises `ConflictError` instead of
overwriting that change:

```python
tags = stash.tags
stash.tags = ["new"]
tags.append("x")            # ConflictError: re-read stash.tags and try again
```

The same applies after a `batch()` that rolled back: a proxy mutated inside it
raises on its next save. Mutate a key through a single read: two separate reads
of the same key are two snapshots, and only the first one to save succeeds. When several processes mutate the same value, do the
read-modify-write inside `batch()` (it holds the write lock, so it cannot
conflict), or catch `ConflictError`, re-read, and retry:

```python
with stash.batch():
    stash.seen.add(item)
```

**Performance.** Each mutation re-encodes the whole top-level value. Inside a
`batch()`, mutations through a proxy you hold are saved once when the batch
ends, so a hot loop should hold the proxy:

```python
with stash.batch():
    log = stash.log
    for event in events:
        log.append(event)   # encoded and written once, at the end
```

### Batching writes

Every assignment commits on its own. For bulk work, `batch()` groups writes into
a single atomic transaction — faster, and all-or-nothing:

```python
with stash.batch():
    for i in range(10_000):
        stash[f"item.{i}"] = i
# one commit; if the block raises, nothing in it is saved

with stash.batch():
    stash.account.balance -= 100
    stash.ledger.append({"delta": -100})   # both land together, or neither
```

Batches nest. A nested batch is a savepoint: if an exception leaves it, only
that inner block is rolled back (and the exception propagates as usual, so if
nothing catches it the outer batch rolls back too). The block holds the
database write lock from start to finish, so concurrent writers (other threads
or other processes) wait, and a read-modify-write such as
`stash.counter += 1` inside a batch is atomic. Keep batches short.

With asyncio, never `await` inside a batch: the batch belongs to the task that
opened it, and a write from another task while it is open raises `StashError`.

### Deleting and clearing

```python
del stash.theme              # delete one value
del stash.settings.window    # delete a namespace and its whole subtree
del stash["settings.theme"]  # item access; dotted = nested path

stash.settings.clear()       # empty a namespace subtree
stash.clear()                # wipe the entire stash
```

Deleting follows the same forgiving/strict split as reading: `del stash.x` is a
no-op if `x` is absent, while `del stash["x"]` raises `KeyError`. Use item access
when you want a missing key to be an error.

### Supported value types

JSON-native types plus a registry of common stdlib types, round-tripped
losslessly (including tuples vs lists and non-string dict keys):

`None`, `bool`, `int`, `float` (including `nan`/`inf`), `str`, `list`, `tuple`,
`dict`, `set`, `frozenset`, `datetime`, `date`, `time`, `timedelta`, `Decimal`,
`UUID`, `bytes`, `bytearray`, `complex`, `pathlib.Path`.

Every row is strict JSON, so SQLite's JSON functions work on it
(`select json_extract(value, '$.theme') from stash`).

Subclasses of these builtins (an `IntEnum`, a `namedtuple`, an `OrderedDict`)
are stored as their base type and read back as a plain `int`, `tuple` or
`dict`, unless you register a codec for them:

```python
register_type(Color, "color", lambda c: c.name, lambda name: Color[name])
```

Unknown types raise `UnsupportedTypeError`. Register your own:

```python
from objstash import register_type

register_type(MyType, "mytype", encode=lambda v: v.to_str(), decode=MyType.from_str)
```

A codec's encoded form may itself contain other registered types, so a value
with `datetime`, `Decimal`, or `set` fields round-trips without extra work.

### Storing your own classes

There is no automatic class persistence — by design. Reconstructing an arbitrary
class by name is exactly what makes `pickle` unsafe (it runs code on load) and
brittle (renaming the class breaks old data). Instead you register the class
explicitly, in one line, and stay in full control. There is no dependency on
`pydantic`; the snippet below only applies if you already use it.

**Dataclasses** (standard library):

```python
from dataclasses import dataclass
from objstash import register_dataclass

@dataclass
class Point:
    x: int
    y: int

register_dataclass(Point, "point")

stash.origin = Point(1, 2)     # persists; reads back as a Point
```

Use `register_dataclass` rather than `register_type(cls, tag, asdict, ...)`:
`asdict` turns nested dataclasses into plain dicts, so a `Point` inside another
dataclass would read back as a dict. Register every dataclass you nest.
Unlike stored lists and dicts, a dataclass is read back as a plain copy: reassign it
(`stash.origin = replace(stash.origin, x=5)`) rather than mutating its fields.

Registered dataclasses work anywhere a value can go, including lists and dicts:

```python
stash.points = [Point(1, 2), Point(3, 4)]
stash.points.append(Point(5, 6))   # persists: the list is a proxy
stash.points[0] = Point(9, 2)      # persists: replaces the item
stash.points[0].x = 9              # NOT persisted: the Point is a plain copy
```

**Pydantic** models:

```python
from pydantic import BaseModel
from objstash import register_type

class User(BaseModel):
    name: str
    age: int

register_type(User, "user", lambda u: u.model_dump(mode="json"), User.model_validate)

stash.user = User(name="Ada", age=36)
```

**Arbitrary objects, at your own risk.** If you need to store something with no
clean JSON form (a trained model, a closure, a complex object graph), you can
opt a specific type into `pickle` — the equivalent of R's `saveRDS` or a manual
`pickle.dump`:

```python
import base64
import pickle

from objstash import register_type

register_type(
    Model,
    "pickle:Model",
    lambda obj: base64.b64encode(pickle.dumps(obj)).decode("ascii"),
    lambda data: pickle.loads(base64.b64decode(data)),
)

stash.model = Model(...)        # now persists
```

This is opt-in and per type on purpose: that value becomes an opaque blob, so
for it you give up the things JSON buys you — it is no longer human-inspectable
or portable, it can break if the class changes, and `pickle.loads` will execute
code on read, so only ever load a database you trust. Prefer a JSON codec when
the type has any reasonable serial form; reach for `pickle` only when it does
not.

Register the type once at import time, before reading values of that type back.

By default Stash never uses `pickle`, so the database is safe to load and
human-inspectable (`sqlite3 app.db 'select * from stash'`) — that guarantee
holds for every type except ones you explicitly opt into `pickle` as above.

### Errors

Every error Stash raises derives from `StashError`, so one `except StashError`
covers the library:

- `UnsupportedTypeError` (also a `TypeError`) — a value has no registered codec.
- `StorageError` — the database could not be opened, read, or written (missing
  directory, not a database file, a locked database that never freed up), the
  stash was used after `close()`, or it was used in a child process after
  `fork()`. The original `sqlite3` error is chained as `__cause__`.
- `ConflictError` — a mutated list/dict/set changed in storage since it was
  read (see *Snapshots and conflicts*). Re-read it and try again.
- A value that cannot be stored for another reason (a failing codec, an int too
  large to write as text, nesting too deep, a string with a lone surrogate)
  raises `StashError`.
- A stored value that cannot be decoded (a corrupted row, or one written with a
  codec that is no longer registered) raises `StashError` naming the key.

Missing keys raise the usual `KeyError` with item access (see above).

## Examples

Runnable scripts in [examples/](examples/):

- [resumable_job.py](examples/resumable_job.py) — a crash-safe job that resumes
  where it left off using a persisted set.
- [persistent_cache.py](examples/persistent_cache.py) — a memoization decorator
  whose cache survives restarts.
- [cli_state.py](examples/cli_state.py) — remembering state between runs
  (run counter, last-run time, recent files).

```bash
uv run python examples/resumable_job.py
```

## Status

Early (alpha). Implemented today: top-level keys, nested namespaces
(`stash.settings.theme`), transparent mutation persistence
(`stash.tags.append(...)`), atomic `batch()` writes, and the type registry — all
with automatic persistence. See [docs/adr/](docs/adr/) for design decisions.

## Concurrency & durability

The database runs in WAL mode with autocommit: every assignment is committed
immediately and is durable across process crashes. Multiple processes may share
a file (many readers, one writer). Assignments are last-write-wins; mutations
of stored containers raise `ConflictError` instead of losing a concurrent
update (see *Snapshots and conflicts*). A writer waits up to 5 seconds for
another one's lock before raising `StorageError`; change that with
`Stash("app.db", timeout=30)`. See
[ADR-0001](docs/adr/ADR-0001-storage-schema.md) and
[ADR-0008](docs/adr/ADR-0008-optimistic-proxy-saves.md) for details.

Open a `Stash` in each process that uses it: a stash opened before `fork()`
(including a fork-based `multiprocessing` pool) refuses to work in the child.
A stash is closed when it is garbage collected, but closing it explicitly
(`stash.close()`, or `with Stash("app.db") as stash:`) releases the file
promptly.

WAL keeps two sidecar files next to the database (`-wal`, `-shm`) while it is in
use — this is normal SQLite behaviour, not a leak. They are reused between runs
and your data always lives in the main file. `stash.checkpoint()` folds the WAL
back into the main file and shrinks it, which is handy before copying or shipping
the database.

## License

MIT
