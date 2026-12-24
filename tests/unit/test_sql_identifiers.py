"""Table and column names pasted into SQL must be plain names.

Values are bound, but the generic helpers build their statement from a dict's
keys and a table argument.  These tests show a crafted name is refused before
it reaches SQLite, and that the row it aimed at is left untouched.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from dreamjob.api.deps import owned_or_404
from dreamjob.db.connection import (
    check_identifiers,
    insert_row,
    update_row,
    upsert_row,
)
from dreamjob.db.driver import sqlite3

CRAFTED = "is_admin=1 --"


@pytest.fixture()
def account_db(tmp_path: Path) -> Path:
    """A bare two-row table: enough to see whether a statement escaped its WHERE."""
    db = tmp_path / "probe.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE account (id TEXT PRIMARY KEY, name TEXT, is_admin INTEGER DEFAULT 0)")
    conn.executemany("INSERT INTO account (id, name) VALUES (?, ?)", [("a", "alice"), ("b", "bob")])
    conn.commit()
    conn.close()
    return db


def _rows(db: Path) -> list[tuple]:
    conn = sqlite3.connect(db)
    try:
        return conn.execute("SELECT id, name, is_admin FROM account ORDER BY id").fetchall()
    finally:
        conn.close()


@pytest.mark.parametrize("name", ["id", "job_seeker_id", "_private", "Col9"])
def test_plain_names_pass(name: str) -> None:
    check_identifiers([name], table="account")


@pytest.mark.parametrize(
    "name",
    [CRAFTED, "name; DROP TABLE account", "9lives", "", "a b", "a-b", 'a"b', "naïve", "a\n", 3, None],
)
def test_anything_else_is_refused(name: object) -> None:
    with pytest.raises(ValueError, match="not a plain SQL name"):
        check_identifiers([name])  # type: ignore[list-item]


def test_a_crafted_table_is_refused() -> None:
    with pytest.raises(ValueError, match="not a plain SQL name"):
        check_identifiers(["id"], table="account WHERE 1=1 --")


def test_update_row_refuses_a_key_that_would_comment_out_the_where(account_db: Path) -> None:
    # Pasted as-is this becomes "SET is_admin=1 --=:..." and updates every row.
    with pytest.raises(ValueError, match="not a plain SQL name"):
        update_row("account", "a", {CRAFTED: "x"}, db_path=account_db)
    assert _rows(account_db) == [("a", "alice", 0), ("b", "bob", 0)]


def test_update_row_still_updates_with_plain_keys(account_db: Path) -> None:
    update_row("account", "a", {"name": "alicia"}, db_path=account_db)
    assert _rows(account_db) == [("a", "alicia", 0), ("b", "bob", 0)]


def test_insert_row_refuses_a_crafted_key(account_db: Path) -> None:
    with pytest.raises(ValueError, match="not a plain SQL name"):
        insert_row("account", {"id": "c", "name) VALUES ('x') --": "y"}, db_path=account_db)
    assert [r[0] for r in _rows(account_db)] == ["a", "b"]


def test_upsert_row_checks_its_conflict_columns_too(account_db: Path) -> None:
    with pytest.raises(ValueError, match="not a plain SQL name"):
        upsert_row("account", {"id": "a", "name": "x"}, ["id) DO NOTHING --"], db_path=account_db)
    assert _rows(account_db) == [("a", "alice", 0), ("b", "bob", 0)]


def test_owned_or_404_refuses_a_crafted_table() -> None:
    # Raised before any query, so no database is needed.
    with pytest.raises(ValueError, match="not a plain SQL name"):
        owned_or_404("account WHERE 1=1 --", "a", "seeker")
