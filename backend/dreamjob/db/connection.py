"""SQLite access layer (CR-408, NFR-102).

Design points that the rest of the codebase depends on:

* WAL mode, so many readers run concurrently with one writer.
* A single global write gate.  SQLite serialises writers anyway; taking the
  gate in-process turns "database is locked" retries into an orderly queue
  (NFR-102).
* All SQL lives here and in ``db/repositories``.  Nothing else in the code
  base issues SQL, which is what keeps a later move to PostgreSQL feasible
  (CR-408).
* Rows come back as ``sqlite3.Row`` and are converted to plain dicts by the
  repositories, so callers never hold a cursor open.

The write gate, and why it is not a bare ``RLock`` any more
-----------------------------------------------------------
It used to be ``threading.RLock()``.  That serialises writers, which is the
invariant, but it says nothing about *who waits and for how long* - and that
turned out to be the half that matters.

1. **An RLock is not fair.**  CPython hands the lock to whichever waiter the
   OS wakes first, and a thread that releases and immediately re-acquires can
   keep winning.  A collection job writing 2,686 plan items does exactly that,
   thousands of times a minute.  A request that wants to write can lose the
   race indefinitely - starvation with no upper bound and nothing in the log.
2. **The wait had no ceiling.**  ``BEGIN IMMEDIATE`` runs *inside* the gate and
   can block for ``busy_timeout`` (15 s) when another *process* holds the
   database - a second uvicorn, a script, a ``sqlite3`` shell.  Each waiter
   pays that in turn, so with W writers queued the last one waits W x 15 s.
   Nothing bounded W, and nothing bounded the wait.

So the gate is explicit: a FIFO queue with two lanes.

* ``interactive`` - anything serving a person.  This is the default, so no
  caller has to know the lane exists.
* ``bulk`` - background job work.  ``jobs/runner.py`` puts every job thread in
  this lane, and interactive writers are served ahead of it.

A job therefore never queues in front of a request.  The worst an interactive
writer can wait is the one transaction already in flight (bounded by
``busy_timeout`` plus its own work), not the thousands of writes a campaign
still has to do.  Both lanes have a deadline: waiting for ever is how an
outage looks from the inside, so a writer that cannot be served raises
:class:`WriteLockTimeout` and the request fails in a way somebody can read.

Strict priority would starve the other side, so after
``_BULK_RELIEF_EVERY`` consecutive interactive grants a queued bulk writer is
let through.  A campaign under continuous API load slows down; it does not
stop.

The gate stays **re-entrant**: the same thread may take it again while it
holds it.  ``write_tx`` inside ``write_tx`` on one thread is a programming
error - SQLite refuses the second ``BEGIN IMMEDIATE`` with "cannot start a
transaction within a transaction" - and failing there is much better than
deadlocking on our own gate (tests/unit/test_runner_isolation.py pins this).
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from collections import deque
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path, PurePath
from typing import Any

from dreamjob.config import get_settings
from dreamjob.db import runtime_guard
from dreamjob.db.driver import assert_safe_sqlite, sqlite3
from dreamjob.observability import db_logging

log = logging.getLogger(__name__)

# -- lanes -------------------------------------------------------------------
#: Serving a person.  The default, so that code which knows nothing about
#: lanes is in the one that gets served first.
INTERACTIVE = "interactive"
#: Background job work (jobs/runner.py puts its threads here).
BULK = "bulk"

#: How long a writer may wait for the gate before giving up.  The interactive
#: budget matches ``PRAGMA busy_timeout`` below: a request that has been
#: waiting a whole busy_timeout for an in-process queue is already a defect,
#: and an error a person can see beats a page that never loads.  Bulk work is
#: patient - a campaign should not fail because the API was busy - but not
#: infinitely so, because an unbounded wait is indistinguishable from a hang.
#: Read through the settings rather than ``os.environ``: pydantic-settings
#: parses ``.env`` itself and does not export it, so reading the environment
#: here would have ignored the value ``.env.example`` tells the operator to
#: set and silently kept the default.
INTERACTIVE_WAIT_SECONDS = 15.0
BULK_WAIT_SECONDS = 600.0

#: How long SQLite itself waits for a database held by another *process*.
#: This is the budget a single ``BEGIN IMMEDIATE`` spends before it reports
#: ``database is locked``; the retry loop below then spends what is left of the
#: lane budget.  Kept as a module constant so the suite can prove the retry by
#: shortening it rather than by mutating a live connection behind the API.
BUSY_TIMEOUT_MS = 15_000

#: ``BEGIN IMMEDIATE`` lock-retry backoff.  SQLite's busy handler already waits
#: ``BUSY_TIMEOUT_MS``; this covers the ``SQLITE_BUSY`` it returns without
#: consulting the handler - a lock that changed hands, or a connection whose
#: timeout was shortened under it.  Retries run until the lane's budget is
#: spent, so a transient lock costs a retry and not the write.
LOCK_RETRY_INITIAL_MS = 25.0
LOCK_RETRY_MAX_MS = 500.0

#: Memory map for reads (NFR-101).  The knowledge base is read far more than it
#: is written and a mapped read avoids a page copy; 256 MiB covers the hot
#: indexes without reserving address space the process cannot use.
MMAP_SIZE_BYTES = 256 * 1024 * 1024

#: Consecutive interactive grants before a queued bulk writer is let through.
_BULK_RELIEF_EVERY = 8


class WriteLockTimeout(TimeoutError):
    """A writer waited longer than its lane allows for the single writer.

    Raised instead of blocking for ever.  Seeing this in a log means writers
    were queued behind one another for longer than the budget - the thing that
    used to be invisible.
    """


class _Waiter:
    """One thread's place in the queue."""

    __slots__ = ("lane",)

    def __init__(self, lane: str) -> None:
        self.lane = lane


class _WriteGate:
    """The single writer of NFR-102, with an explicit queue.

    Re-entrant per thread, FIFO within a lane, interactive before bulk, with a
    deadline on every wait and counters the log can quote.
    """

    def __init__(self) -> None:
        self._cv = threading.Condition()
        self._owner: int | None = None
        self._owner_lane: str = INTERACTIVE
        self._depth = 0
        self._queues: dict[str, deque[_Waiter]] = {INTERACTIVE: deque(), BULK: deque()}
        self._interactive_streak = 0

    # -- the queue ----------------------------------------------------------
    def _next(self) -> _Waiter | None:
        """Which waiter is entitled to the gate right now."""
        interactive, bulk = self._queues[INTERACTIVE], self._queues[BULK]
        if interactive and bulk:
            # Anti-starvation: continuous API load must slow a campaign down,
            # not stop it.
            if self._interactive_streak >= _BULK_RELIEF_EVERY:
                return bulk[0]
            return interactive[0]
        if interactive:
            return interactive[0]
        if bulk:
            return bulk[0]
        return None

    def acquire(self, lane: str, timeout: float) -> float:
        """Take the single writer.  Returns the wait in milliseconds.

        Re-entrant: a thread that already holds the gate is let straight back
        in, and pays nothing.
        """
        me = threading.get_ident()
        started = time.perf_counter()
        with self._cv:
            if self._owner == me:
                self._depth += 1
                return 0.0
            waiter = _Waiter(lane)
            queue = self._queues[lane]
            queue.append(waiter)
            try:
                granted = self._cv.wait_for(
                    lambda: self._owner is None and self._next() is waiter, timeout
                )
            finally:
                # Leaving the queue is the same act whether we were granted or
                # timed out, and either way the head of the queue may have
                # changed for somebody else.
                try:
                    queue.remove(waiter)
                except ValueError:  # pragma: no cover - only if granted twice
                    pass
                self._cv.notify_all()
            if not granted:
                raise WriteLockTimeout(
                    f"waited {timeout:.0f}s for the single writer in the {lane} lane "
                    f"({self.queued()} writer(s) queued); the write was not attempted"
                )
            self._owner = me
            self._owner_lane = lane
            self._depth = 1
            if lane == INTERACTIVE:
                self._interactive_streak += 1
            else:
                self._interactive_streak = 0
            return (time.perf_counter() - started) * 1000.0

    def release(self) -> None:
        with self._cv:
            if self._owner != threading.get_ident():  # pragma: no cover - a bug elsewhere
                raise RuntimeError("the write gate was released by a thread not holding it")
            self._depth -= 1
            if self._depth == 0:
                self._owner = None
                self._cv.notify_all()

    # -- introspection, for the log ----------------------------------------
    def queued(self) -> int:
        return len(self._queues[INTERACTIVE]) + len(self._queues[BULK])

    def state(self) -> str:
        """One short string naming who holds the gate and who is waiting."""
        return (
            f"held_by={self._owner_lane if self._owner is not None else '-'} "
            f"queued_interactive={len(self._queues[INTERACTIVE])} "
            f"queued_bulk={len(self._queues[BULK])}"
        )


_write_gate = _WriteGate()
_local = threading.local()


#: A plain SQL name: letters, digits and underscores, not starting with a digit.
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


def check_identifiers(names: Iterable[str], table: str | None = None) -> None:
    """Raise ``ValueError`` unless ``table`` and every name are plain SQL names.

    Values always travel as bound parameters, but table and column names
    cannot: the generic helpers paste a dict's keys into the statement.  A key
    such as ``"is_admin=1 --"`` would otherwise rewrite the statement (there,
    comment the ``WHERE`` out and update every row).  Every caller passes names
    from the code today; this keeps a key that came from a request from ever
    becoming SQL.
    """
    for name in ([table] if table is not None else []) + list(names):
        if not isinstance(name, str) or not _IDENTIFIER.match(name):
            raise ValueError(f"not a plain SQL name: {name!r}")


def new_id() -> str:
    """Opaque primary key.  Random UUID4 hex - no ordering information."""
    return uuid.uuid4().hex


def utcnow() -> str:
    """Canonical timestamp format used in every TEXT date column."""
    return datetime.now(UTC).isoformat(timespec="seconds")


def to_json(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, default=str)


def from_json(value: Any, default: Any = None) -> Any:
    if value in (None, ""):
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------------------
# Which lane this thread writes in
# ---------------------------------------------------------------------------
def current_write_lane() -> str:
    """The lane this thread's writes queue in.  ``interactive`` by default."""
    return getattr(_local, "write_lane", INTERACTIVE)


def set_write_lane(lane: str) -> str:
    """Put this thread in a lane for good.  Returns the lane it was in.

    Used by ``jobs/runner.py`` for its pool threads, which exist only to run
    job work; everything else stays interactive without having to know.
    """
    previous = current_write_lane()
    _local.write_lane = lane
    return previous


@contextmanager
def write_lane(lane: str) -> Iterator[None]:
    """Run a block of work in one lane, then restore the previous one."""
    previous = set_write_lane(lane)
    try:
        yield
    finally:
        set_write_lane(previous)


def _wait_budget(lane: str) -> float:
    settings = get_settings()
    if lane == BULK:
        return float(getattr(settings, "bulk_write_wait_seconds", BULK_WAIT_SECONDS))
    return float(getattr(settings, "write_wait_seconds", INTERACTIVE_WAIT_SECONDS))


def _configure(conn: sqlite3.Connection) -> None:
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    # How long SQLite itself waits for a database held by another *process*.
    # The in-process gate above is what stops threads of this process from
    # queueing on it; this is for the second uvicorn, the script, the shell.
    conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA synchronous=NORMAL")
    # 64 MB page cache; the knowledge base is read-heavy (NFR-101).
    conn.execute("PRAGMA cache_size=-64000")
    # Memory-mapped reads (NFR-101).  Reads dominate writes, and a mapped read
    # avoids copying each page through the page cache.
    conn.execute(f"PRAGMA mmap_size={MMAP_SIZE_BYTES}")


def _is_lock_error(exc: BaseException) -> bool:
    """True for SQLite's two "somebody else has the writer" errors."""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def _ensure_write_pragmas(conn: sqlite3.Connection) -> None:
    """Re-assert the pragmas a writer depends on before it takes the lock.

    ``busy_timeout`` is per-connection and mutable at run time; anything that
    shortens it - the lock tests, a script, an older helper - makes the next
    writer give up in a fraction of the configured budget, which is exactly
    how 296 audit inserts failed in under a second while the configured value
    was 15 s.  Reading the pragma costs a few microseconds and turns a dropped
    write into a wait.
    """
    try:
        row = conn.execute("PRAGMA busy_timeout").fetchone()
        current = int(row[0]) if row is not None else 0
    except sqlite3.Error:  # pragma: no cover - a closed connection fails later anyway
        return
    if current != BUSY_TIMEOUT_MS:
        conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    # WAL is persistent, but a connection opened against a copy that was not
    # yet in WAL (or switched underneath us) would serialise readers too.
    try:
        mode = conn.execute("PRAGMA journal_mode").fetchone()
        if mode is not None and str(mode[0]).lower() != "wal":
            conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.Error:  # pragma: no cover - the begin below will surface it
        pass


def _begin_immediate(conn: sqlite3.Connection, budget: float, lane: str) -> None:
    """``BEGIN IMMEDIATE``, retrying a lock until ``budget`` seconds are spent.

    SQLite's busy handler already waits ``BUSY_TIMEOUT_MS`` for us, and the
    in-process gate keeps this process's writers apart.  What is left is the
    ``SQLITE_BUSY`` SQLite returns *without* consulting the handler - a
    deadlock it will not resolve by waiting, or a timeout shortened under the
    connection.  Those are retried with exponential backoff so that a brief
    lock costs a retry; a lock that outlives the lane's budget still fails,
    and still says so.
    """
    deadline = time.monotonic() + budget
    delay = LOCK_RETRY_INITIAL_MS / 1000.0
    attempt = 0
    while True:
        _ensure_write_pragmas(conn)
        try:
            conn.execute("BEGIN IMMEDIATE")
            return
        except sqlite3.OperationalError as exc:
            if not _is_lock_error(exc):
                # Includes "cannot start a transaction within a transaction":
                # a nested write is a defect, not contention, and is not retried.
                raise
            attempt += 1
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            sleep_for = min(delay, remaining)
            log.warning(
                "write lock retry lane=%s attempt=%d wait_ms=%.0f remaining_ms=%.0f error=%s",
                lane, attempt, sleep_for * 1000.0, remaining * 1000.0, exc,
            )
            time.sleep(sleep_for)
            delay = min(delay * 2.0, LOCK_RETRY_MAX_MS / 1000.0)


def get_connection(db_path: Path | None = None) -> sqlite3.Connection:
    """One connection per thread.  Safe to call from anywhere."""
    path = db_path or get_settings().abs_db_path
    key = f"conn_{path}"
    conn = getattr(_local, key, None)
    if conn is None:
        assert_safe_sqlite()
        path.parent.mkdir(parents=True, exist_ok=True)
        # Refuses a file the Docker container (or, from inside it, Windows) is
        # using: see db/runtime_guard.py for why that corrupts it.
        runtime_guard.hold(path)
        conn = sqlite3.connect(
            str(path), check_same_thread=False, timeout=BUSY_TIMEOUT_MS / 1000.0
        )
        _configure(conn)
        # NFR-701: statement visibility.  No-op unless DREAMJOB_LOG_SQL is on.
        db_logging.attach(conn)
        setattr(_local, key, conn)
    return conn


def read_only_uri(path: PurePath) -> str:
    """The SQLite URI that opens the absolute ``path`` read-only.

    ``as_uri`` percent-encodes the path: a '#' or '?' in a folder name would
    otherwise end the file name early.  A Windows network path, which is also
    what ``resolve`` makes of a mapped drive, comes out as ``file://server/...``;
    SQLite refuses a server name there and wants it in the path, after four slashes.
    """
    uri = path.as_uri()
    if not uri.startswith("file:///"):
        uri = "file:////" + uri.removeprefix("file://")
    return f"{uri}?mode=ro"


def database_health(db_path: Path | None = None, max_errors: int = 5) -> str | None:
    """Run SQLite's ``quick_check``; ``None`` when the file is sound, else what is wrong.

    A corrupt database does not stop a caller that only catches errors per
    task: every task fails, each failure is logged and retried, and nothing
    tells the person that the whole store is gone.  That is how a scheduled
    pass kept failing every hour for a day without anybody seeing it.  This
    check lets the scheduler refuse to run on a broken file and say so once.

    It opens its own read-only connection rather than the thread's: the shared
    connection's setup issues ``PRAGMA journal_mode=WAL``, which is itself one
    of the statements a corrupt file refuses.  ``quick_check`` skips the
    index-to-table cross-check that ``integrity_check`` does, which keeps it at
    about 1.6 s on a 400 MB database, cheap enough for every scheduled pass.
    A file that does not exist yet is not corrupt: the migrator creates it.
    """
    path = db_path or get_settings().abs_db_path
    if not path.exists():
        return None
    # Read-only still maps the -shm index, so the other runtime must not be in.
    assert_safe_sqlite()
    runtime_guard.hold(path)
    try:
        conn = sqlite3.connect(read_only_uri(path.resolve()), uri=True)
        try:
            rows = conn.execute(f"PRAGMA quick_check({int(max_errors)})").fetchall()
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        return str(exc)
    lines = [str(r[0]) for r in rows]
    return None if lines == ["ok"] else "\n".join(lines)


def checkpoint(mode: str = "PASSIVE") -> dict[str, int]:
    """Collapse the write-ahead log back into the database.

    A WAL that never checkpoints grows without bound - one installation reached
    3.3 GB of WAL against a 1.85 GB database, which slows every reader and
    inflates every backup.  SQLite checkpoints automatically, but only when no
    other connection holds a read transaction open; a long-lived reader can pin
    the WAL indefinitely.  ``PASSIVE`` never blocks and is safe while the API is
    serving; ``TRUNCATE`` is for boot, when nothing else is attached.

    Returns ``{busy, log, checkpointed}`` in frames; ``busy`` non-zero means a
    reader pinned the log and the next call should try again.
    """
    mode = (mode or "PASSIVE").upper()
    if mode not in {"PASSIVE", "FULL", "RESTART", "TRUNCATE"}:
        mode = "PASSIVE"
    try:
        row = get_connection().execute(f"PRAGMA wal_checkpoint({mode})").fetchone()
    except Exception:  # noqa: BLE001 - storage hygiene must never crash a caller
        log.exception("WAL checkpoint (%s) failed", mode)
        return {"busy": -1, "log": -1, "checkpointed": -1}
    if row is None:
        return {"busy": -1, "log": -1, "checkpointed": -1}
    result = {"busy": int(row[0]), "log": int(row[1]), "checkpointed": int(row[2])}
    if result["busy"]:
        log.info(
            "WAL checkpoint (%s) was busy: %d frame(s) still in the log", mode, result["log"]
        )
    return result


def close_thread_connections() -> None:
    """Drop every connection this thread has opened.

    Pool threads outlive the job that borrowed them (``jobs/runner.py``), and a
    connection is a file handle onto a database that may since have been
    replaced - which in the test suite means writing into a deleted inode.  A
    thread that has finished its job hands its connections back.
    """
    for key in [k for k in vars(_local) if k.startswith("conn_")]:
        conn = getattr(_local, key, None)
        delattr(_local, key)
        try:
            conn.close()
        except Exception:  # noqa: BLE001 - a connection still in use is not ours to break
            pass


@contextmanager
def read_tx(db_path: Path | None = None) -> Iterator[sqlite3.Connection]:
    """Read-only usage.  Concurrent with other readers and with the writer.

    Deliberately does not touch the write gate.  Under WAL a reader never
    waits for a writer, and that is what makes the API's own reads survive a
    campaign (NFR-102).
    """
    yield get_connection(db_path)


@contextmanager
def write_tx(
    db_path: Path | None = None,
    *,
    lane: str | None = None,
    timeout: float | None = None,
) -> Iterator[sqlite3.Connection]:
    """Serialised write transaction.  Commits on success, rolls back on error.

    ``lane`` defaults to this thread's lane (:func:`set_write_lane`), so job
    work queues behind requests without any call site knowing about it.
    """
    conn = get_connection(db_path)
    lane = lane or current_write_lane()
    budget = _wait_budget(lane) if timeout is None else timeout
    # NFR-701: duration, lock waits and rollbacks.  ``tx`` is a shared no-op
    # object when logging is off, except on failure - a write that could not
    # commit is always worth a line.
    tx = db_logging.begin_write()
    try:
        waited_ms = _write_gate.acquire(lane, budget)
    except WriteLockTimeout as exc:
        # Never reached the database, but it is a write that did not happen,
        # which is exactly what NFR-701 says has to be on the record.
        tx.failed(exc)
        raise
    try:
        try:
            # Retry a cross-process lock for the whole lane budget with
            # backoff, rather than letting SQLite's first "database is
            # locked" end the write.
            _begin_immediate(conn, budget, lane)
            # Both halves of the wait, separately: ``gate`` is this process
            # queueing behind its own writers, ``begin`` is SQLite waiting for
            # somebody else's.  Reporting one number for the two is how a
            # queue gets mistaken for a slow database.
            tx.acquired(gate_wait_ms=waited_ms, lane=lane)
            yield conn
            conn.commit()
        except Exception as exc:
            conn.rollback()
            tx.failed(exc)
            raise
        tx.committed()
    finally:
        _write_gate.release()


def _unseal(row: dict) -> dict:
    """Return the row with NFR-201 sealed columns opened for its job seeker.

    The import is local so the connection layer stays importable without the
    crypto dependency, and so a test that swaps the connection cache does not
    drag the security package in with it.
    """
    try:
        from dreamjob.security import at_rest  # noqa: PLC0415

        return at_rest.unseal_row(row) or row
    except Exception:  # noqa: BLE001 - reading a row is never worth a crash here
        log.debug("Could not unseal a row; returning it as stored", exc_info=True)
        return row


def query_all(sql: str, params: tuple | dict = (), db_path: Path | None = None) -> list[dict]:
    cur = get_connection(db_path).execute(sql, params)
    try:
        return [_unseal(dict(r)) for r in cur.fetchall()]
    finally:
        cur.close()


def query_one(sql: str, params: tuple | dict = (), db_path: Path | None = None) -> dict | None:
    cur = get_connection(db_path).execute(sql, params)
    try:
        row = cur.fetchone()
        return _unseal(dict(row)) if row else None
    finally:
        cur.close()


def execute(sql: str, params: tuple | dict = (), db_path: Path | None = None) -> int:
    with db_logging.writing_sql(sql), write_tx(db_path) as conn:
        cur = conn.execute(sql, params)
        return cur.rowcount


def insert_row(table: str, values: dict, db_path: Path | None = None) -> str:
    """Insert a dict, JSON-encoding any nested structures.  Returns the id."""
    values = dict(values)
    values.setdefault("id", new_id())
    payload = {k: (to_json(v) if isinstance(v, (dict, list)) else v) for k, v in values.items()}
    check_identifiers(payload, table)
    cols = ", ".join(payload)
    marks = ", ".join(f":{k}" for k in payload)
    with db_logging.writing(table, "INSERT", values["id"]), write_tx(db_path) as conn:
        conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", payload)
    return values["id"]


def insert_row_versioned(
    table: str,
    values: dict,
    version_sql: str,
    version_params: tuple | dict = (),
    *,
    version_column: str = "version",
    db_path: Path | None = None,
) -> str:
    """Insert a row whose version is allocated inside the insert transaction.

    A ``MAX(version) + 1`` read followed by a *separate* insert can see the same
    maximum twice and collide on the table's ``UNIQUE`` version key.  The
    single-writer gate makes that unlikely, not impossible - the two statements
    were two transactions.  Reading and inserting on one connection removes it.
    Returns the id.
    """
    values = dict(values)
    values.setdefault("id", new_id())
    payload = {k: (to_json(v) if isinstance(v, (dict, list)) else v) for k, v in values.items()}
    payload.pop(version_column, None)
    with db_logging.writing(table, "INSERT", values["id"]), write_tx(db_path) as conn:
        row = conn.execute(version_sql, version_params).fetchone()
        payload[version_column] = int((row[0] if row else 0) or 0) + 1
        check_identifiers(payload, table)
        cols = ", ".join(payload)
        marks = ", ".join(f":{k}" for k in payload)
        conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", payload)
    return values["id"]


def delete_then_insert(
    table: str,
    rows: list[dict],
    delete_sql: str,
    delete_params: tuple | dict = (),
    db_path: Path | None = None,
) -> list[str]:
    """Replace a set: one DELETE and every INSERT in a single transaction.

    "This list is now this" was a delete followed by one insert per row, each
    its own transaction - a failure in the middle left the set partly replaced.
    """
    ids: list[str] = []
    with write_tx(db_path) as conn:
        conn.execute(delete_sql, delete_params)
        for values in rows:
            payload_values = dict(values)
            payload_values.setdefault("id", new_id())
            payload = {
                k: (to_json(v) if isinstance(v, (dict, list)) else v)
                for k, v in payload_values.items()
            }
            check_identifiers(payload, table)
            cols = ", ".join(payload)
            marks = ", ".join(f":{k}" for k in payload)
            conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", payload)
            ids.append(payload_values["id"])
    return ids


def upsert_row(
    table: str, values: dict, conflict_cols: list[str], db_path: Path | None = None
) -> None:
    values = dict(values)
    payload = {k: (to_json(v) if isinstance(v, (dict, list)) else v) for k, v in values.items()}
    check_identifiers([*payload, *conflict_cols], table)
    cols = ", ".join(payload)
    marks = ", ".join(f":{k}" for k in payload)
    updates = ", ".join(f"{k}=excluded.{k}" for k in payload if k not in conflict_cols)
    conflict = ", ".join(conflict_cols)
    # If the payload carries nothing but the conflict key, "DO UPDATE SET" with
    # an empty assignment list is a syntax error; doing nothing is the intent.
    action = f"DO UPDATE SET {updates}" if updates else "DO NOTHING"
    sql = f"INSERT INTO {table} ({cols}) VALUES ({marks}) ON CONFLICT({conflict}) {action}"
    with db_logging.writing(table, "UPSERT", values.get("id")), write_tx(db_path) as conn:
        conn.execute(sql, payload)


def update_row(table: str, row_id: str, values: dict, db_path: Path | None = None) -> None:
    if not values:
        return
    payload = {k: (to_json(v) if isinstance(v, (dict, list)) else v) for k, v in values.items()}
    check_identifiers(payload, table)
    sets = ", ".join(f"{k}=:{k}" for k in payload)
    payload["__id"] = row_id
    with db_logging.writing(table, "UPDATE", row_id), write_tx(db_path) as conn:
        conn.execute(f"UPDATE {table} SET {sets} WHERE id=:__id", payload)
