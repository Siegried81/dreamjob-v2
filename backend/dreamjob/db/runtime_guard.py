"""Keep two runtimes (Windows and the Docker container) off the same database.

SQLite's locks and its WAL index (the ``-shm`` file, which every connection
memory-maps) only work between processes of one operating system.  The Docker
container sees ``data/`` through a bind mount from the Windows host, so a
Windows process and the container each lock and map their own copy of that
state and neither sees the other's writes.  The first checkpoint that runs on
a stale view writes pages over live ones, and the file is corrupt.

The guard: every process that opens the database leaves a heartbeat file in
``<db>.runtimes/``, named after its runtime (OS and host name) and pid, and
rewritten by one daemon thread.  A process refuses to open the database while
a fresh heartbeat from *another* runtime exists.  Processes of the same
runtime (the Windows API and the Windows scheduler, say) share the file as
SQLite intends and do not block one another.  A heartbeat older than
``STALE_AFTER_SECONDS`` is a process that died without cleaning up and is
ignored, so a crash never locks the database out for good.

Three details matter more than they look:

* Freshness is measured with file modification times, both stamped by the
  same filesystem: the heartbeat's, and a probe the reader writes next to it.
  The two sides' clocks are not compared, because the Docker VM clock can lag
  the host after a sleep, and a lagging writer would look dead.
* A claim is checked again after it is written.  Two sides starting in the
  same second both see an empty folder; the second check makes at least one
  of them back out instead of both going ahead.
* The heartbeat thread keeps looking.  A runtime that slipped past the check
  (an image built before the guard existed) is reported as CRITICAL in the
  log rather than never noticed.
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import platform
import socket
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

#: How often a holder rewrites its heartbeat.
HEARTBEAT_SECONDS = 30.0
#: A heartbeat older than this belongs to a process that is gone.  Four missed
#: beats, so a busy machine pausing a thread for a minute is not "gone".
STALE_AFTER_SECONDS = 120.0
#: A heartbeat being replaced at the moment it is read cannot be opened on
#: Windows.  Read again this many times before treating the file as absent.
READ_ATTEMPTS = 3

_lock = threading.Lock()
_held: dict[Path, Path] = {}
_thread: threading.Thread | None = None


class OtherRuntimeActive(RuntimeError):
    """Another runtime (the container, or Windows) is using this database."""


def runtime_id() -> str:
    """``Windows:HOST`` or ``Linux:<container host name>``: one value per OS instance.

    The OS is part of it because WSL reports the Windows host name.
    """
    return f"{platform.system()}:{socket.gethostname()}"


def _folder(db_path: Path) -> Path:
    return db_path.parent / f"{db_path.name}.runtimes"


def _safe(text: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in text)


def _beat(file: Path) -> None:
    payload = {"runtime": runtime_id(), "pid": os.getpid(), "heartbeat_at": time.time()}
    tmp = file.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(tmp, file)


def _filesystem_now(folder: Path) -> float:
    """The folder's filesystem clock: the mtime of a probe written just now."""
    probe = folder / f".probe-{_safe(runtime_id())}-{os.getpid()}-{threading.get_ident()}"
    try:
        probe.write_bytes(b"")
        return probe.stat().st_mtime
    except OSError:
        return time.time()
    finally:
        try:
            probe.unlink(missing_ok=True)
        except OSError:
            pass


def _read(file: Path) -> tuple[dict, float] | None:
    """A heartbeat's content and mtime, retried while a writer replaces it."""
    for attempt in range(READ_ATTEMPTS):
        try:
            mtime = file.stat().st_mtime
            data = json.loads(file.read_text(encoding="utf-8"))
            if isinstance(data, dict) and "runtime" in data and "pid" in data:
                return data, mtime
            return None
        except FileNotFoundError:
            return None  # released between the listing and the read
        except (OSError, ValueError):
            if attempt + 1 < READ_ATTEMPTS:
                time.sleep(0.05)
    return None


def other_runtimes(db_path: Path) -> list[dict]:
    """Live heartbeats on ``db_path`` from a runtime other than this one."""
    folder = _folder(db_path)
    if not folder.is_dir():
        return []
    now = _filesystem_now(folder)
    mine = runtime_id()
    found = []
    for file in folder.glob("*.json"):
        read = _read(file)
        if read is None:
            continue
        data, mtime = read
        age = now - mtime
        if data.get("runtime") != mine and age < STALE_AFTER_SECONDS:
            found.append({**data, "age_seconds": max(0, round(age))})
    return found


def describe(holders: list[dict], db_path: Path) -> str:
    who = ", ".join(f"{h['runtime']} pid {h['pid']} ({h['age_seconds']}s ago)" for h in holders)
    return (
        f"{db_path} is in use by another runtime: {who}. This process "
        f"({runtime_id()}) did not open it. SQLite locking does not work between "
        "Windows and the Docker container, and using the file from both corrupts it. "
        "Stop the other one first (docker compose down, or stop the Windows server "
        "and the 'DreamJob alerts' task). If that process is already gone, its "
        f"heartbeat expires {int(STALE_AFTER_SECONDS)}s after its last beat."
    )


def hold(db_path: Path) -> None:
    """Refuse a database another runtime is using, else start this process's heartbeat.

    Idempotent per path: the first connection of a process pays for it, the
    rest return at once.
    """
    db_path = Path(db_path).resolve()
    with _lock:
        if db_path in _held:
            return
        holders = other_runtimes(db_path)
        if holders:
            raise OtherRuntimeActive(describe(holders, db_path))
        folder = _folder(db_path)
        folder.mkdir(parents=True, exist_ok=True)
        file = folder / f"{_safe(runtime_id())}-{os.getpid()}.json"
        _beat(file)
        # Somebody on the other side may have checked the empty folder in the
        # same instant.  Whoever sees the other's claim now backs out.
        holders = other_runtimes(db_path)
        if holders:
            file.unlink(missing_ok=True)
            raise OtherRuntimeActive(describe(holders, db_path))
        _held[db_path] = file
        _start_heartbeat()


def _start_heartbeat() -> None:
    """One daemon thread per process beats, and keeps watching, for every database it holds."""
    global _thread
    if _thread is not None and _thread.is_alive():
        return

    def _loop() -> None:
        while True:
            time.sleep(HEARTBEAT_SECONDS)
            with _lock:
                held = list(_held.items())
            for db_path, file in held:
                if not file.parent.is_dir():
                    # The folder went with the database (a test's tmp_path, a
                    # restore): nothing left to hold.
                    with _lock:
                        _held.pop(db_path, None)
                    continue
                try:
                    _beat(file)
                except OSError:  # a missed beat is retried; four in a row read as gone
                    log.warning("Could not refresh the database heartbeat %s", file)
                holders = other_runtimes(db_path)
                if holders:
                    log.critical(
                        "Two runtimes are using the database at once: %s",
                        describe(holders, db_path),
                    )

    _thread = threading.Thread(target=_loop, name="db-runtime-heartbeat", daemon=True)
    _thread.start()


def release_all() -> None:
    """Remove this process's heartbeats (at exit)."""
    with _lock:
        files = list(_held.values())
        _held.clear()
    for file in files:
        try:
            file.unlink(missing_ok=True)
        except OSError:
            pass


atexit.register(release_all)
