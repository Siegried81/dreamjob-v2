"""Windows and the Docker container must never use the same database file.

Their SQLite locks and ``-shm`` index do not see each other through the bind
mount, so a connection from each side corrupts the file.  These tests pin the
guard in ``db/runtime_guard.py``.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest
from dreamjob.db import connection, runtime_guard
from dreamjob.monitoring import scheduler

CONTAINER = "Linux:dreamjob-container"


def _heartbeat(db: Path, runtime: str, age: float = 0.0, pid: int = 4242) -> Path:
    folder = db.parent / f"{db.name}.runtimes"
    folder.mkdir(parents=True, exist_ok=True)
    file = folder / f"{runtime.replace(':', '_')}-{pid}.json"
    # The writer's own clock is deliberately wrong: only the file's mtime counts.
    file.write_text(
        json.dumps({"runtime": runtime, "pid": pid, "heartbeat_at": 0}), encoding="utf-8"
    )
    stamp = time.time() - age
    os.utime(file, (stamp, stamp))
    return file


@pytest.fixture
def db(tmp_path: Path) -> Path:
    yield tmp_path / "guarded.db"
    connection.close_thread_connections()
    runtime_guard.release_all()


def test_a_live_container_heartbeat_blocks_the_connection(db: Path) -> None:
    _heartbeat(db, CONTAINER)
    with pytest.raises(runtime_guard.OtherRuntimeActive, match=CONTAINER):
        connection.get_connection(db)
    assert not db.exists()


def test_freshness_ignores_the_writer_clock(db: Path) -> None:
    # The container's clock lagging the host after a sleep must not make its
    # heartbeat look dead: ``heartbeat_at`` is 0 (1970) in this file.
    _heartbeat(db, CONTAINER, age=1.0)
    assert [h["runtime"] for h in runtime_guard.other_runtimes(db)] == [CONTAINER]


def test_the_same_runtime_shares_the_file(db: Path) -> None:
    # The Windows API and the Windows scheduler are one OS: SQLite's own
    # locking works between them, so the guard must not get in the way.
    _heartbeat(db, runtime_guard.runtime_id(), pid=os.getpid() + 1)
    conn = connection.get_connection(db)
    assert conn.execute("SELECT 1").fetchone()[0] == 1


def test_a_stale_heartbeat_is_a_dead_process(db: Path) -> None:
    _heartbeat(db, CONTAINER, age=runtime_guard.STALE_AFTER_SECONDS + 5)
    conn = connection.get_connection(db)
    assert conn.execute("SELECT 1").fetchone()[0] == 1


def test_a_claim_that_raced_another_side_backs_out(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Both sides saw an empty folder; the container's heartbeat lands between
    # this process's first check and its own write.
    real = runtime_guard.other_runtimes
    calls = {"n": 0}

    def racing(path: Path) -> list[dict]:
        calls["n"] += 1
        if calls["n"] == 1:
            _heartbeat(db, CONTAINER)
            return []
        return real(path)

    monkeypatch.setattr(runtime_guard, "other_runtimes", racing)
    with pytest.raises(runtime_guard.OtherRuntimeActive):
        runtime_guard.hold(db)
    mine = db.parent / f"{db.name}.runtimes"
    assert [f.name for f in mine.glob("*.json")] == [f"{CONTAINER.replace(':', '_')}-4242.json"]


def test_opening_leaves_a_heartbeat_the_other_side_can_see(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connection.get_connection(db)
    files = list((db.parent / f"{db.name}.runtimes").glob("*.json"))
    assert len(files) == 1
    data = json.loads(files[0].read_text(encoding="utf-8"))
    assert data["runtime"] == runtime_guard.runtime_id()
    assert data["pid"] == os.getpid()
    # Seen from the container, this process is the other runtime.
    monkeypatch.setattr(runtime_guard, "runtime_id", lambda: CONTAINER)
    assert [h["pid"] for h in runtime_guard.other_runtimes(db.resolve())] == [os.getpid()]


def test_release_removes_the_heartbeat(db: Path) -> None:
    connection.get_connection(db)
    folder = db.parent / f"{db.name}.runtimes"
    assert list(folder.glob("*.json"))
    runtime_guard.release_all()
    assert list(folder.glob("*.json")) == []


def test_a_half_written_file_is_not_a_heartbeat(db: Path) -> None:
    folder = db.parent / f"{db.name}.runtimes"
    folder.mkdir(parents=True)
    (folder / "Linux_x-1.json").write_text('{"runtime": "Linux:x", "pid"', encoding="utf-8")
    assert runtime_guard.other_runtimes(db) == []


def test_the_refusal_says_what_to_stop(db: Path) -> None:
    _heartbeat(db, CONTAINER)
    with pytest.raises(runtime_guard.OtherRuntimeActive) as caught:
        runtime_guard.hold(db)
    assert "docker compose down" in str(caught.value)
    assert "expires" in str(caught.value)


def test_scheduler_pass_is_skipped_while_the_container_holds_the_file(
    db: Path, caplog: pytest.LogCaptureFixture
) -> None:
    assert scheduler.skip_for_other_runtime(db) is False
    _heartbeat(db.resolve(), CONTAINER)
    with caplog.at_level("WARNING"):
        assert scheduler.skip_for_other_runtime(db) is True
    assert "Scheduler pass skipped" in caplog.text
    assert not db.exists()


def test_the_health_check_is_guarded_too(db: Path) -> None:
    # quick_check opens the file read-only, which still maps the -shm index.
    sqlite3_db = connection.get_connection(db)
    sqlite3_db.execute("CREATE TABLE t (x)")
    connection.close_thread_connections()
    runtime_guard.release_all()
    _heartbeat(db.resolve(), CONTAINER)
    with pytest.raises(runtime_guard.OtherRuntimeActive):
        connection.database_health(db.resolve())
