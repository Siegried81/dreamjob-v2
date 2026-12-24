"""Rows ``.recover`` left broken: found, reported, and in ``vacancy`` repaired.

What is pinned down here:

* ``quick_check`` says ``ok`` on a row whose text is not UTF-8 while a normal
  read of it fails, which is why the scan exists at all;
* ``broken_rows`` finds such a row by rowid, and a vacancy whose
  ``collected_at`` is not a timestamp (or is a BLOB) even when its text
  reads; it skips the
  ``lost_and_found`` debris of ``.recover`` and BLOB values such as
  encrypted secrets;
* ``repair_vacancies`` deletes a broken vacancy nothing uses together with
  its provenance, keeps one an opportunity points to (``ON DELETE SET NULL``
  would empty it) and clears only its unreadable cells, dates a glued
  ``collected_at`` from its first opportunity, computes a cleared
  ``dedup_key`` again only when its inputs survived and nobody else holds
  it, leaves alone a row whose own id is unreadable, whose text all reads or
  that no opportunity can date, and never touches any other table;
* the scheduler still runs its tasks, logs the count once at ERROR across
  checks, puts it in the pass summary, says so when the scan failed rather
  than repeating the last count, and scans again on the next tick after a
  lock, and every 10 minutes after another failure or while known rows
  remain, not only once an hour;
* the log line names ``--repair`` only when ``vacancy`` is listed.

No network is involved; every test runs on its own migrated database.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import secrets
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from dreamjob.config import get_settings
from dreamjob.db.connection import close_thread_connections, database_health
from dreamjob.db.driver import sqlite3
from dreamjob.db.text_check import broken_rows, describe, repair_vacancies
from dreamjob.monitoring.scheduler import (
    BROKEN_RESCAN_SECONDS,
    DB_CHECK_SECONDS,
    SCAN_AGAIN_SECONDS,
    Scheduler,
    Task,
)
from dreamjob.pipeline.dedup import vacancy_dedup_key

_ENV_KEYS = ("DREAMJOB_DATA_DIR", "DREAMJOB_DB_PATH", "DREAMJOB_MASTER_KEY", "DREAMJOB_ENV")

#: Bytes ``.recover`` left in a real vacancy: a lone continuation byte is not UTF-8.
GARBAGE = "78120\x80\x81-Mcomp".encode("latin-1")
WHEN = "2026-11-30T13:00:00+00:00"
NOTHING_DONE = {"deleted": 0, "provenance_deleted": 0, "cleared": [], "dedup_key_missing": [],
                "skipped": [], "search_index_rebuilt": False}


@pytest.fixture(autouse=True)
def isolated_db(tmp_path: Path) -> Iterator[Path]:
    saved = {k: os.environ.get(k) for k in _ENV_KEYS}
    db = tmp_path / "data" / "test.db"
    os.environ["DREAMJOB_DATA_DIR"] = str(tmp_path / "data")
    os.environ["DREAMJOB_DB_PATH"] = str(db)
    os.environ["DREAMJOB_MASTER_KEY"] = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()
    os.environ["DREAMJOB_ENV"] = "development"
    get_settings.cache_clear()

    from dreamjob.db.migrator import migrate

    migrate()
    yield db

    close_thread_connections()
    for key, value in saved.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    get_settings.cache_clear()


def _raw(db: Path) -> sqlite3.Connection:
    """A plain connection, foreign keys off, to plant rows the app would refuse."""
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA foreign_keys=OFF")
    return conn


def _vacancy(
    conn: sqlite3.Connection,
    vid: str,
    title: bytes | str = "Data engineer",
    collected_at: str | bytes = WHEN,
) -> int:
    """Insert a vacancy whose title may be raw bytes stored as TEXT; return its rowid."""
    value = title if isinstance(title, str) else None
    cur = conn.execute(
        "INSERT INTO vacancy (id, title, collected_at) VALUES (?, COALESCE(?, CAST(? AS TEXT)), ?)",
        (vid, value, None if value is not None else title, collected_at),
    )
    conn.commit()
    return cur.lastrowid


def _opportunity(conn: sqlite3.Connection, oid: str, vacancy_id: str | bytes) -> None:
    conn.execute(
        "INSERT INTO opportunity (id, job_seeker_id, campaign_id, kind, title, vacancy_id, "
        "created_at, updated_at) VALUES (?, 'js', 'c', 'vacancy', 't', CAST(? AS TEXT), 'now', 'now')",
        (oid, vacancy_id),
    )
    conn.commit()


def _provenance(conn: sqlite3.Connection, pid: str, vacancy_id: str) -> None:
    conn.execute(
        "INSERT INTO provenance (id, entity_type, entity_id, created_at) VALUES (?, 'vacancy', ?, 'now')",
        (pid, vacancy_id),
    )
    conn.commit()


def test_quick_check_passes_a_row_that_cannot_be_read(isolated_db: Path) -> None:
    conn = _raw(isolated_db)
    _vacancy(conn, "bad", GARBAGE)
    with pytest.raises(sqlite3.OperationalError, match="UTF-8"):
        conn.execute("SELECT title FROM vacancy").fetchall()
    conn.close()
    assert database_health() is None


def test_a_sound_database_has_no_broken_rows() -> None:
    assert broken_rows() == {}


def test_the_scan_reaches_a_file_under_a_folder_with_uri_characters(tmp_path: Path) -> None:
    # '#' and '%' would cut or rewrite a raw ``file:`` URI and the scan would
    # open another path; the planted row proves it read this one.
    folder = tmp_path / "data#1 %41"
    folder.mkdir()
    db = folder / "x.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE note (v TEXT)")
    conn.execute("INSERT INTO note (v) VALUES (CAST(? AS TEXT))", (GARBAGE,))
    conn.commit()
    conn.close()
    assert broken_rows(db) == {"note": [1]}


def test_the_scan_finds_unreadable_and_glued_rows_and_skips_debris(isolated_db: Path) -> None:
    conn = _raw(isolated_db)
    _vacancy(conn, "good")
    unreadable = _vacancy(conn, "bad", GARBAGE)
    glued = _vacancy(conn, "glued", collected_at="ye344e72862004d1a98b27458")
    conn.execute("CREATE TABLE lost_and_found_0 (id INTEGER PRIMARY KEY, c0 TEXT)")
    conn.execute("INSERT INTO lost_and_found_0 (c0) VALUES (CAST(? AS TEXT))", (GARBAGE,))
    conn.commit()
    conn.close()
    assert broken_rows() == {"vacancy": sorted([unreadable, glued])}


def test_a_blob_in_place_of_a_date_is_glued(isolated_db: Path) -> None:
    conn = _raw(isolated_db)
    glued = _vacancy(conn, "blob_date", collected_at=b"\x01\x02")
    conn.close()
    assert broken_rows() == {"vacancy": [glued]}
    assert repair_vacancies()["deleted"] == 1
    assert broken_rows() == {}


def test_repair_deletes_a_glued_row_whose_id_is_null(isolated_db: Path) -> None:
    conn = _raw(isolated_db)
    conn.execute("INSERT INTO vacancy (id, title, collected_at) VALUES (NULL, 't', 'res?')")
    conn.commit()
    conn.close()
    assert repair_vacancies()["deleted"] == 1
    assert broken_rows() == {}


def test_repair_rebuilds_a_search_index_the_delete_left_inconsistent(isolated_db: Path) -> None:
    # Indexed from one text, holding another: what a glued row looks like.
    conn = _raw(isolated_db)
    conn.execute("DROP TRIGGER vacancy_fts_after_insert")
    glued = _vacancy(conn, "glued", "Data engineer", collected_at="res?")
    conn.execute("INSERT INTO vacancy_fts (rowid, title) VALUES (?, 'Pastry chef')", (glued,))
    conn.commit()
    conn.close()

    assert repair_vacancies()["search_index_rebuilt"] is True

    conn = _raw(isolated_db)
    conn.execute("INSERT INTO vacancy_fts (vacancy_fts, rank) VALUES ('integrity-check', 1)")
    conn.close()


def test_the_scan_opens_a_database_whose_folder_name_has_a_hash(isolated_db: Path, tmp_path: Path) -> None:
    conn = _raw(isolated_db)
    _vacancy(conn, "bad", GARBAGE)
    conn.close()
    odd = tmp_path / "C#" / "copy.db"
    odd.parent.mkdir()
    source, target = _raw(isolated_db), sqlite3.connect(odd)
    source.backup(target)  # a byte copy would leave out what is still in the WAL
    source.close()
    target.close()
    assert database_health(odd) is None
    assert broken_rows(odd) == {"vacancy": [1]}


def test_a_comment_in_a_create_statement_does_not_hide_a_table(isolated_db: Path) -> None:
    conn = _raw(isolated_db)
    conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT -- not a VIRTUAL TABLE\n)")
    conn.execute("INSERT INTO notes (body) VALUES (CAST(? AS TEXT))", (GARBAGE,))
    conn.commit()
    conn.close()
    assert broken_rows() == {"notes": [1]}


def test_the_log_line_names_repair_only_for_vacancy() -> None:
    assert "--repair for vacancy" in describe({"vacancy": [1]})
    # Some vacancies are left alone by --repair: the line must not send the
    # reader back to a command that changes nothing for them.
    assert "skipped" in describe({"vacancy": [1]})
    other = describe({"company": [3]})
    assert "--repair" not in other and "by hand" in other
    both = describe({"vacancy": [1], "company": [3]})
    assert "--repair for vacancy" in both and "by hand" in both


def test_a_blob_is_not_text(isolated_db: Path) -> None:
    conn = _raw(isolated_db)
    conn.execute(
        "INSERT INTO job_seeker (id, email, display_name, totp_secret_enc, created_at, updated_at) "
        "VALUES ('js', 'a@b.c', 'A', ?, 'now', 'now')",
        (b"\x80\xff\x00ciphertext",),
    )
    conn.commit()
    conn.close()
    assert broken_rows() == {}


def test_repair_deletes_unused_rows_with_their_provenance(isolated_db: Path) -> None:
    conn = _raw(isolated_db)
    _vacancy(conn, "good")
    _vacancy(conn, "orphan", GARBAGE)
    _vacancy(conn, "glued", collected_at="res?")
    for pid, vid in (("p1", "orphan"), ("p2", "glued"), ("p3", "good")):
        _provenance(conn, pid, vid)
    conn.close()

    result = repair_vacancies()

    assert result == {**NOTHING_DONE, "deleted": 2, "provenance_deleted": 2, "other_tables": {}}
    conn = _raw(isolated_db)
    assert {r[0] for r in conn.execute("SELECT id FROM vacancy")} == {"good"}
    assert {r[0] for r in conn.execute("SELECT entity_id FROM provenance")} == {"good"}
    conn.close()
    assert broken_rows() == {}


def _referenced_vacancy(conn: sqlite3.Connection, **garbage_in: bool) -> int:
    """A vacancy an opportunity uses, with GARBAGE in the columns named True."""
    rowid = _vacancy(conn, "used")
    conn.execute(
        "UPDATE vacancy SET location = 'Brussels', company_name_raw = 'Acme', "
        "source_url = 'https://jobs.example/1' WHERE id = 'used'"
    )
    for column, bad in garbage_in.items():
        if bad:
            conn.execute(f"UPDATE vacancy SET {column} = CAST(? AS TEXT) WHERE id = 'used'", (GARBAGE,))
    conn.commit()
    _opportunity(conn, "o1", "used")
    conn.execute("UPDATE opportunity SET created_at = '2026-10-04T16:11:30+00:00'")
    conn.commit()
    return rowid


def _cells(db: Path, *columns: str) -> tuple:
    conn = _raw(db)
    row = conn.execute(f"SELECT {', '.join(columns)} FROM vacancy WHERE id = 'used'").fetchone()
    conn.close()
    return row


def test_repair_deletes_the_embeddings_of_a_deleted_vacancy(isolated_db: Path) -> None:
    conn = _raw(isolated_db)
    _vacancy(conn, "orphan", GARBAGE)
    _vacancy(conn, "good")
    for eid, vid in (("e1", "orphan"), ("e2", "good")):
        conn.execute(
            "INSERT INTO embedding (id, entity_type, entity_id, model, dim, vector, created_at) "
            "VALUES (?, 'vacancy', ?, 'm', 1, x'00', 'now')",
            (eid, vid),
        )
    conn.commit()
    conn.close()

    repair_vacancies()

    conn = _raw(isolated_db)
    assert {r[0] for r in conn.execute("SELECT entity_id FROM embedding")} == {"good"}
    conn.close()


def test_the_search_index_stays_consistent_after_a_repair(isolated_db: Path) -> None:
    # The FTS triggers see the bad bytes on delete and on update.
    conn = _raw(isolated_db)
    _vacancy(conn, "orphan", GARBAGE)
    _referenced_vacancy(conn, title=True, description=True)
    conn.close()

    repair_vacancies()

    conn = _raw(isolated_db)
    conn.execute("INSERT INTO vacancy_fts (vacancy_fts, rank) VALUES ('integrity-check', 1)")
    conn.close()


def test_a_date_written_another_way_is_not_debris(isolated_db: Path) -> None:
    conn = _raw(isolated_db)
    _vacancy(conn, "spaced", collected_at="2026-10-04 12:00:00")
    _vacancy(conn, "date_only", collected_at="2026-10-04")
    conn.close()
    assert broken_rows() == {}
    assert repair_vacancies()["deleted"] == 0


def test_repair_does_not_rebuild_the_dedup_key_of_a_glued_row(isolated_db: Path) -> None:
    # Its readable title and URL may belong to another record.
    conn = _raw(isolated_db)
    used = _referenced_vacancy(conn, dedup_key=True)
    conn.execute("UPDATE vacancy SET collected_at = 'res?' WHERE id = 'used'")
    conn.commit()
    conn.close()

    result = repair_vacancies()

    assert result == {**NOTHING_DONE, "cleared": [used], "dedup_key_missing": [used], "other_tables": {}}
    assert _cells(isolated_db, "dedup_key") == (None,)


def test_repair_clears_a_referenced_row_and_dates_it_from_its_opportunity(
    isolated_db: Path, caplog: pytest.LogCaptureFixture
) -> None:
    conn = _raw(isolated_db)
    used = _referenced_vacancy(conn, description=True, required_skills=True)
    conn.execute("UPDATE vacancy SET collected_at = 'res?' WHERE id = 'used'")
    conn.commit()
    conn.close()

    with caplog.at_level(logging.WARNING, logger="dreamjob.db.text_check"):
        result = repair_vacancies()

    # It leaves the scan, so the log is where a person learns to check it.
    assert f"check by hand: rowids {used}" in caplog.text

    assert result == {**NOTHING_DONE, "cleared": [used], "other_tables": {}}
    description, skills, location, collected_at = _cells(
        isolated_db, "description", "required_skills", "location", "collected_at"
    )
    assert (description, skills, location) == (None, None, "Brussels")
    assert collected_at == "2026-10-04T16:11:30+00:00"
    conn = _raw(isolated_db)
    assert conn.execute("SELECT vacancy_id FROM opportunity").fetchone()[0] == "used"
    conn.close()
    assert broken_rows() == {}


def test_repair_writes_u_fffd_into_a_not_null_column(isolated_db: Path) -> None:
    conn = _raw(isolated_db)
    _referenced_vacancy(conn, title=True)
    conn.close()

    repair_vacancies()

    assert _cells(isolated_db, "title") == ("78120\ufffd\ufffd-Mcomp",)


def test_repair_gives_a_numeric_not_null_column_its_default(isolated_db: Path) -> None:
    conn = _raw(isolated_db)
    used = _referenced_vacancy(conn, confidence=True)
    conn.close()

    result = repair_vacancies()

    assert result["cleared"] == [used]
    assert _cells(isolated_db, "confidence, typeof(confidence)") == (0.7, "real")


def test_a_failed_index_check_does_not_lose_the_repair(
    isolated_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dreamjob.db import text_check

    def locked(_db: object) -> bool:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(text_check, "_check_search_index", locked)
    conn = _raw(isolated_db)
    _vacancy(conn, "orphan", GARBAGE)
    conn.close()

    result = repair_vacancies()

    assert result["deleted"] == 1 and result["search_index_rebuilt"] is None
    assert broken_rows() == {}


def test_a_corrupt_file_clears_the_last_row_count(monkeypatch: pytest.MonkeyPatch) -> None:
    from dreamjob.monitoring import scheduler as scheduler_mod

    monkeypatch.setattr(scheduler_mod, "database_health", lambda: "*** in database main ***")
    sched = Scheduler(tasks=[])
    sched.db_broken = {"vacancy": 5}
    assert asyncio.run(sched.database_ok()) is False
    assert sched.status()["database"]["broken_rows"] == {}


def test_repair_recomputes_a_dedup_key_whose_inputs_survived(isolated_db: Path) -> None:
    conn = _raw(isolated_db)
    used = _referenced_vacancy(conn, dedup_key=True)
    conn.close()

    result = repair_vacancies()

    assert result == {**NOTHING_DONE, "cleared": [used], "other_tables": {}}
    assert _cells(isolated_db, "dedup_key") == (
        vacancy_dedup_key("Data engineer", "Acme", "Brussels", None, "https://jobs.example/1"),
    )


def test_repair_leaves_no_dedup_key_when_an_input_was_cleared(isolated_db: Path) -> None:
    # Built without its URL, the key would never match the next collection's.
    conn = _raw(isolated_db)
    used = _referenced_vacancy(conn, dedup_key=True, source_url=True)
    conn.close()

    result = repair_vacancies()

    assert result == {**NOTHING_DONE, "cleared": [used], "dedup_key_missing": [used], "other_tables": {}}
    assert _cells(isolated_db, "dedup_key", "source_url") == (None, None)


def test_repair_leaves_no_dedup_key_when_another_vacancy_holds_it(isolated_db: Path) -> None:
    conn = _raw(isolated_db)
    taken = vacancy_dedup_key("Data engineer", "Acme", "Brussels", None, "https://jobs.example/1")
    conn.execute(
        "INSERT INTO vacancy (id, title, collected_at, dedup_key) VALUES ('twin', 'x', ?, ?)",
        (WHEN, taken),
    )
    conn.commit()
    used = _referenced_vacancy(conn, dedup_key=True)
    conn.close()

    result = repair_vacancies()

    assert result == {**NOTHING_DONE, "cleared": [used], "dedup_key_missing": [used], "other_tables": {}}
    assert _cells(isolated_db, "dedup_key") == (None,)


@pytest.mark.parametrize("usable", [True, False])
def test_repair_ignores_an_opportunity_date_recover_broke(isolated_db: Path, usable: bool) -> None:
    # ``.recover`` can glue an opportunity too: its date may be unreadable (which
    # would abort the whole repair) or no date at all (which would leave the row glued).
    conn = _raw(isolated_db)
    rowid = _referenced_vacancy(conn, title=True)
    conn.execute("UPDATE vacancy SET collected_at = 'res?' WHERE id = 'used'")
    conn.execute("UPDATE opportunity SET campaign_id = 'c1'")  # one offer per campaign
    _opportunity(conn, "o2", "used")
    conn.execute(
        "UPDATE opportunity SET created_at = CAST(? AS TEXT) WHERE id = 'o2'", (b"2026-01-01" + GARBAGE,)
    )
    conn.execute("UPDATE opportunity SET campaign_id = 'c2' WHERE id = 'o2'")
    _opportunity(conn, "o3", "used")
    conn.execute("UPDATE opportunity SET created_at = '000 junk' WHERE id = 'o3'")
    if not usable:
        conn.execute("UPDATE opportunity SET created_at = 'junk' WHERE id = 'o1'")
    conn.commit()
    conn.close()

    result = repair_vacancies()

    if usable:
        assert result["cleared"] == [rowid]
        assert _cells(isolated_db, "collected_at") == ("2026-10-04T16:11:30+00:00",)
    else:
        assert result["skipped"] == [rowid] and result["cleared"] == []


def test_repair_leaves_a_glued_row_no_opportunity_can_date(isolated_db: Path) -> None:
    # Pointed to by a foreign key other than opportunity's, so no date stands in.
    conn = _raw(isolated_db)
    rowid = _vacancy(conn, "used", GARBAGE, collected_at="res?")
    conn.execute("CREATE TABLE bookmark (id INTEGER PRIMARY KEY, vacancy_id TEXT REFERENCES vacancy(id))")
    conn.execute("INSERT INTO bookmark (vacancy_id) VALUES ('used')")
    conn.commit()
    conn.close()

    result = repair_vacancies()

    assert result == {**NOTHING_DONE, "skipped": [rowid], "other_tables": {}}
    assert broken_rows() == {"vacancy": [rowid]}


def test_repair_deletes_an_unused_row_whose_own_id_is_unreadable(isolated_db: Path) -> None:
    conn = _raw(isolated_db)
    conn.execute(
        "INSERT INTO vacancy (id, title, collected_at) VALUES (CAST(? AS TEXT), 't', ?)",
        (b"ab\x80", WHEN),
    )
    conn.execute(
        "INSERT INTO provenance (id, entity_type, entity_id, created_at) "
        "VALUES ('p1', 'vacancy', CAST(? AS TEXT), 'now')",
        (b"ab\x80",),
    )
    conn.commit()
    conn.close()

    result = repair_vacancies()

    # The provenance row held the same unreadable id, so the scan lists it too.
    assert result == {**NOTHING_DONE, "deleted": 1, "provenance_deleted": 1,
                      "other_tables": {"provenance": 1}}
    assert broken_rows() == {}


def test_repair_leaves_a_row_whose_own_id_is_unreadable(isolated_db: Path) -> None:
    conn = _raw(isolated_db)
    conn.execute(
        "INSERT INTO vacancy (id, title, collected_at) VALUES (CAST(? AS TEXT), CAST(? AS TEXT), ?)",
        (b"ab\x80", GARBAGE, WHEN),
    )
    conn.commit()
    _opportunity(conn, "o1", b"ab\x80")
    rowid = conn.execute("SELECT rowid FROM vacancy").fetchone()[0]
    conn.close()

    result = repair_vacancies()

    # The opportunity holds the same unreadable id, so it is reported, not touched.
    assert result == {**NOTHING_DONE, "skipped": [rowid], "other_tables": {"opportunity": 1}}
    assert broken_rows()["vacancy"] == [rowid]


def test_repair_leaves_a_referenced_glued_row_whose_text_reads(isolated_db: Path) -> None:
    conn = _raw(isolated_db)
    rowid = _vacancy(conn, "glued", collected_at="res?")
    _opportunity(conn, "o1", "glued")
    conn.close()

    result = repair_vacancies()

    assert result == {**NOTHING_DONE, "skipped": [rowid], "other_tables": {}}


def test_repair_never_touches_another_table(isolated_db: Path) -> None:
    conn = _raw(isolated_db)
    conn.execute(
        "INSERT INTO job_seeker (id, email, display_name, created_at, updated_at) "
        "VALUES ('js', 'a@b.c', CAST(? AS TEXT), 'now', 'now')",
        (GARBAGE,),
    )
    conn.commit()
    conn.close()

    result = repair_vacancies()

    assert result == {**NOTHING_DONE, "other_tables": {"job_seeker": 1}}
    conn = _raw(isolated_db)
    assert conn.execute("SELECT count(*) FROM job_seeker").fetchone()[0] == 1
    conn.close()


def test_the_scheduler_runs_its_tasks_and_reports_broken_rows_once(
    isolated_db: Path, caplog: pytest.LogCaptureFixture
) -> None:
    conn = _raw(isolated_db)
    _vacancy(conn, "bad", GARBAGE)
    conn.close()
    calls: list[str] = []
    sched = Scheduler(tasks=[Task("probe", 60, lambda: calls.append("ran") or {"ok": True}, "probe")])
    later = datetime.now(UTC) + timedelta(seconds=DB_CHECK_SECONDS + 1)

    with caplog.at_level(logging.ERROR, logger="dreamjob.monitoring.scheduler"):
        outcome = asyncio.run(sched.run_due())
        # A second, uncached check finds the same count and stays quiet.
        assert asyncio.run(sched.database_ok(later)) is True

    assert calls == ["ran"]
    assert outcome["broken_rows"] == {"vacancy": 1}
    assert "database" not in outcome
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1 and "vacancy: 1 row;" in errors[0].getMessage()


def test_the_scan_runs_again_within_the_hour_until_it_is_clean(
    isolated_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dreamjob.monitoring import scheduler as scheduler_mod

    conn = _raw(isolated_db)
    _vacancy(conn, "bad", GARBAGE)
    conn.close()
    real = scheduler_mod.broken_rows
    calls: list[int] = []

    def counted() -> dict:
        calls.append(1)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        return real()

    monkeypatch.setattr(scheduler_mod, "broken_rows", counted)
    sched = Scheduler(tasks=[])
    start = datetime.now(UTC)

    # The first scan is locked out; the next tick, inside the hour, scans again.
    assert asyncio.run(sched.database_ok(start)) is True
    assert sched.db_scan_error == "database is locked"
    assert asyncio.run(sched.database_ok(start + timedelta(seconds=60))) is True
    assert sched.db_scan_error is None and sched.db_broken == {"vacancy": 1}

    # Two checks a second apart, as --once makes, scan once.
    assert asyncio.run(sched.database_ok(start + timedelta(seconds=61))) is True
    assert len(calls) == 2

    # A repair shows on the next tick, and a clean scan is then trusted.
    repair_vacancies()
    # Known rows are not re-read on the next tick, only after the longer wait.
    assert asyncio.run(sched.database_ok(start + timedelta(seconds=60 + SCAN_AGAIN_SECONDS))) is True
    assert len(calls) == 2
    later = start + timedelta(seconds=60 + BROKEN_RESCAN_SECONDS)
    assert asyncio.run(sched.database_ok(later)) is True
    assert sched.db_broken == {}
    assert asyncio.run(sched.database_ok(later + timedelta(seconds=BROKEN_RESCAN_SECONDS))) is True
    assert len(calls) == 3


def test_status_shows_the_broken_rows_and_one_traceback_per_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from dreamjob.monitoring import scheduler as scheduler_mod

    def broken() -> dict:
        raise ValueError("schema oddity")

    monkeypatch.setattr(scheduler_mod, "broken_rows", broken)
    sched = Scheduler(tasks=[])
    start = datetime.now(UTC)
    with caplog.at_level(logging.WARNING, logger="dreamjob.monitoring.scheduler"):
        asyncio.run(sched.database_ok(start))
        asyncio.run(sched.database_ok(start + timedelta(seconds=SCAN_AGAIN_SECONDS)))

    assert sum(1 for r in caplog.records if r.exc_info) == 1
    assert sched.status()["database"]["scan_error"] == "schema oddity"
    sched.db_scan_error, sched.db_broken = None, {"vacancy": 2}
    assert sched.status()["database"]["broken_rows"] == {"vacancy": 2}


def test_an_operational_error_that_is_not_a_lock_gets_a_traceback(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from dreamjob.monitoring import scheduler as scheduler_mod

    def cannot_open() -> dict:
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(scheduler_mod, "broken_rows", cannot_open)
    sched = Scheduler(tasks=[])
    with caplog.at_level(logging.WARNING, logger="dreamjob.monitoring.scheduler"):
        asyncio.run(sched.database_ok())

    assert sum(1 for r in caplog.records if r.exc_info) == 1
    assert sched.db_scan_error == "unable to open database file"


def test_a_failed_scan_is_reported_instead_of_the_last_count(monkeypatch: pytest.MonkeyPatch) -> None:
    from dreamjob.monitoring import scheduler as scheduler_mod

    def locked() -> dict:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(scheduler_mod, "broken_rows", locked)
    sched = Scheduler(tasks=[])
    sched.db_broken = {"vacancy": 3}

    outcome = asyncio.run(sched.run_due())

    assert outcome["broken_rows"] == {"scan_failed": "database is locked", "last_known": {"vacancy": 3}}


def test_a_table_name_holding_a_quote_is_scanned(isolated_db: Path) -> None:
    conn = _raw(isolated_db)
    conn.execute('CREATE TABLE "we""ird" ("co""l" TEXT)')
    conn.execute('INSERT INTO "we""ird" VALUES (CAST(? AS TEXT))', (GARBAGE,))
    conn.commit()
    conn.close()

    assert broken_rows() == {'we"ird': [1]}


def test_a_lasting_scan_error_is_retried_at_the_slower_pace(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only a lock is worth retrying soon: any other error would re-read the file every tick."""
    from dreamjob.monitoring import scheduler as scheduler_mod

    calls: list[int] = []

    def fails() -> dict:
        calls.append(1)
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(scheduler_mod, "broken_rows", fails)
    sched = Scheduler(tasks=[])
    start = datetime.now(UTC)

    asyncio.run(sched.database_ok(start))
    asyncio.run(sched.database_ok(start + timedelta(seconds=SCAN_AGAIN_SECONDS)))
    assert len(calls) == 1
    asyncio.run(sched.database_ok(start + timedelta(seconds=BROKEN_RESCAN_SECONDS)))
    assert len(calls) == 2
