"""The SQLite driver: a version without the WAL-reset bug, used everywhere.

The stdlib module on Windows (Python 3.14.7) links SQLite 3.50.4, inside the
3.7.0 to 3.51.2 range of the WAL-reset bug, and this app runs WAL with many
connections and a second process.  These tests pin the fix: the driver is
current, the connection refuses an old one, and no module reaches the
database through the stdlib module or around the runtime guard.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from dreamjob.db import connection, driver
from dreamjob.db.driver import sqlite3

ROOT = Path(__file__).resolve().parents[2]


def test_driver_links_a_sqlite_with_the_wal_reset_fix() -> None:
    assert sqlite3.sqlite_version_info >= driver.MIN_SAFE_SQLITE
    assert driver.MIN_SAFE_SQLITE == (3, 51, 3)


def test_driver_has_fts5() -> None:
    # The knowledge base search is FTS5; a driver built without it would
    # fail on the first migration, not at import.
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE VIRTUAL TABLE t USING fts5(body)")
    conn.close()


def test_old_sqlite_is_refused(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 50, 4))
    monkeypatch.setattr(sqlite3, "sqlite_version", "3.50.4")
    with pytest.raises(RuntimeError, match="WAL-reset"):
        connection.get_connection(tmp_path / "refused.db")
    assert not (tmp_path / "refused.db").exists()


def test_connection_errors_are_the_driver_classes(tmp_path: Path) -> None:
    # An ``except sqlite3.IntegrityError`` only works if both sides use the
    # same module: the stdlib class does not catch sqlean's error.
    conn = connection.get_connection(tmp_path / "classes.db")
    conn.execute("CREATE TABLE u (id INTEGER PRIMARY KEY)")
    conn.execute("INSERT INTO u VALUES (1)")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO u VALUES (1)")
    connection.close_thread_connections()


def _python_files() -> list[Path]:
    files = []
    for folder in ("backend/dreamjob", "scripts", "tests"):
        files += [p for p in (ROOT / folder).rglob("*.py") if "__pycache__" not in p.parts]
    return files


def test_no_module_imports_the_stdlib_sqlite3() -> None:
    # Parsed, not grepped: ``import sqlite3 as db`` or an import inside a
    # function must be caught too, because its exception classes would not
    # match the ones sqlean raises.
    offenders = []
    for path in _python_files():
        if path.name == "driver.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import) and any(a.name == "sqlite3" for a in node.names):
                offenders.append(f"{path.relative_to(ROOT)}:{node.lineno}")
            if isinstance(node, ast.ImportFrom) and node.module == "sqlite3":
                offenders.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert offenders == []


def test_every_direct_connect_goes_through_the_runtime_guard() -> None:
    # get_connection holds the guard; a script that opens the file itself
    # must call runtime_guard.hold first, or it can open the database from
    # the wrong side of the Docker bind mount.
    offenders = []
    for folder in ("backend/dreamjob", "scripts"):
        for path in (ROOT / folder).rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            if path.name == "connection.py" or "sqlite3.connect(" not in text:
                continue
            # db/backup.py connects directly only to the snapshot it creates;
            # it reads the live file through get_connection, which holds.
            if path.name == "backup.py" and "get_connection(db_path).backup(" in text:
                continue
            if "runtime_guard.hold(" not in text:
                offenders.append(str(path.relative_to(ROOT)))
    assert offenders == []
