"""The daily database backup: verified before it counts, and bounded in size."""

from __future__ import annotations

from pathlib import Path

import pytest
from dreamjob.db import backup, connection, runtime_guard
from dreamjob.db.driver import sqlite3
from dreamjob.monitoring import scheduler


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "live.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE note (id INTEGER PRIMARY KEY, body TEXT)")
    conn.executemany("INSERT INTO note (body) VALUES (?)", [(f"row {i} " * 40,) for i in range(2000)])
    conn.commit()
    conn.close()
    yield path
    connection.close_thread_connections()
    runtime_guard.release_all()


def test_a_backup_restores_to_the_same_rows(db: Path, tmp_path: Path) -> None:
    folder = tmp_path / "backups"
    result = backup.make_backup(db, folder, keep=2)
    archive = folder / result["file"]
    assert archive.name.endswith(".db.gz")
    assert [p.name for p in folder.iterdir()] == [archive.name]  # no .partial left behind
    # Compressed: the text-heavy rows shrink a lot, which is what keeps two
    # copies of the real 754 MB database near 400 MB.
    assert archive.stat().st_size < db.stat().st_size / 3
    restored = sqlite3.connect(backup.extract(archive))
    assert restored.execute("SELECT count(*) FROM note").fetchone()[0] == 2000
    assert restored.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    restored.close()


def test_only_the_newest_copies_are_kept(db: Path, tmp_path: Path) -> None:
    folder = tmp_path / "backups"
    folder.mkdir()
    for stamp in ("20260101-000000", "20260102-000000"):
        (folder / f"dreamjob-{stamp}.db.gz").write_bytes(b"old")
    result = backup.make_backup(db, folder, keep=2)
    assert [p.name for p in backup.backups(folder)] == [
        "dreamjob-20260102-000000.db.gz",
        result["file"],
    ]
    assert result["removed"] == 1


def test_a_corrupt_snapshot_never_replaces_a_good_copy(db: Path, tmp_path: Path) -> None:
    # The 25 November backup copied a damaged file. Garbage over the table's
    # pages reproduces that: the backup API copies pages as they are.
    with db.open("r+b") as raw:
        raw.seek(4096 * 3)
        raw.write(b"\xff" * 4096 * 4)
    folder = tmp_path / "backups"
    folder.mkdir()
    good = folder / "dreamjob-20260101-000000.db.gz"
    good.write_bytes(b"the last good copy")
    with pytest.raises((RuntimeError, sqlite3.DatabaseError)):
        backup.make_backup(db, folder, keep=1)
    assert [p.name for p in folder.iterdir()] == [good.name]


def test_extract_does_not_overwrite(db: Path, tmp_path: Path) -> None:
    archive = tmp_path / "backups" / backup.make_backup(db, tmp_path / "backups")["file"]
    backup.extract(archive)
    with pytest.raises(FileExistsError):
        backup.extract(archive)


def test_the_scheduler_runs_it_daily() -> None:
    task = scheduler.DEFAULT_TASKS[[t.name for t in scheduler.DEFAULT_TASKS].index("db_backup")]
    assert task.interval_seconds == 86400
    assert task.enabled
