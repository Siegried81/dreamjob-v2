"""Find the rows ``.recover`` left broken, and repair them in ``vacancy``.

``quick_check`` and ``integrity_check`` look at the file's structure: pages,
cells, indexes.  They say ``ok`` for a row whose TEXT value holds bytes that
are not UTF-8, because to SQLite that is a well-formed cell.  Python cannot
read it, though: the driver raises ``Could not decode to UTF-8`` and the
*whole* query fails, not just that row.  A knowledge-base query that meets
one drops the vacancy being written, every pass, while ``quick_check`` keeps
saying the file is sound.

Those rows come from ``sqlite3 .recover``.  It rebuilds rows from damaged
pages and glues cells from different records together, so a vacancy can end
up with an id in ``collected_at`` and part of an HTTP header in
``source_url``.  Some glued rows hold valid UTF-8 and still carry wrong
values.  The field that gives them away is ``collected_at``, which the code
always writes as an ISO timestamp.  The test is kept loose on purpose: only
a vacancy whose ``collected_at`` does not even start with a ``YYYY-MM-DD``
date counts as glued, so a value written another way (a space instead of the
``T``, a date alone) is never taken for debris and deleted.

``broken_rows`` scans every ordinary table with a rowid (the schema has no
``WITHOUT ROWID`` table) for text that is not UTF-8, and
``vacancy`` for that timestamp shape.  Skipped: virtual FTS tables and their
shadow tables, which read the same bytes, and the ``lost_and_found*`` tables
``.recover`` itself fills with the cells it could not place, which are debris
by definition and which the app never reads.  The scan is a single read of
each table, about a second on a database of 795 MB, so the scheduler runs it
with ``quick_check``.

``repair_vacancies`` only touches ``vacancy``: those rows are collected data
that the next collection brings back.  Every other table holds the person's
own data, or cascades into it (``ON DELETE CASCADE`` from ``job_seeker``,
``company``, ``opportunity``), so its rows are reported and left for a person
to decide.  Each row is checked again inside the write transaction, since the
scan ran before the lock was taken.

* A broken vacancy no foreign key points to is deleted, with its
  ``provenance`` and ``embedding`` rows (their ``entity_id`` is not a foreign
  key, so they would be left as orphans).  The deleted ids go to the log.
* One that is pointed to is kept, because ``opportunity.vacancy_id`` is
  ``ON DELETE SET NULL`` and deleting it would empty the opportunity's offer
  without a word.  Only its unreadable cells are cleared, to NULL where the
  column allows it, else to the text decoded with U+FFFD in place of the bad
  bytes, so a lost value reads as missing rather than as a wrong one.  A
  glued ``collected_at`` becomes the creation date of the first opportunity
  made from the offer, the latest it can have been collected.
* A cleared ``dedup_key`` is computed again only when none of the fields it
  is built from was cleared, the row is not glued (its readable cells may
  come from another record), and no other vacancy already holds it.  A key
  built from cleared fields would never match the one the next collection
  computes; such a row is left with a NULL key and reported, and the fuzzy match
  covers it.  A glued row kept this way leaves the scan, so its rowid goes to
  the log: its readable cells may belong to another offer.
* Left alone and reported: a row whose own ``id`` is unreadable (rewriting
  the id would cut the very link that kept it), a glued row whose text all
  reads (nothing says which of its cells are wrong), and a glued row with no
  opportunity whose own date reads.

    python -m dreamjob.db.text_check            # list the broken rows
    python -m dreamjob.db.text_check --repair   # fix the broken vacancies
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path

from dreamjob.config import get_settings
from dreamjob.db import runtime_guard
from dreamjob.db.connection import read_only_uri, write_tx
from dreamjob.db.driver import assert_safe_sqlite, sqlite3
from dreamjob.pipeline.dedup import assign_dedup_key

log = logging.getLogger("dreamjob.db.text_check")

#: The one table whose unreadable rows are repaired, see the module docstring.
REPAIRABLE = "vacancy"

#: Name prefix of the tables ``.recover`` writes its unplaced cells to.
RECOVER_DEBRIS = "lost_and_found"

#: Text that starts with a ``YYYY-MM-DD`` date.
DATE_GLOB = "'[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'"

#: A vacancy whose ``collected_at`` is not an ISO timestamp was glued by ``.recover``.
#: The column has TEXT affinity, so a glued number is stored as text; only a
#: glued BLOB keeps another type, and it is no date either.
GLUED_VACANCY = (
    "(typeof(collected_at) <> 'text' OR "
    f"collected_at NOT GLOB {DATE_GLOB})"
)

#: The vacancy fields ``dedup_key`` is built from (``pipeline/dedup.py``).
DEDUP_INPUTS = frozenset({"title", "company_name_raw", "location", "posted_at", "source_url"})

#: How long the scan waits for a writer's lock before giving up on this pass.
SCAN_BUSY_SECONDS = 15.0


def _unreadable(value: object) -> bool:
    """True for bytes that are not UTF-8: what the driver cannot turn into a str."""
    if not isinstance(value, bytes):
        return False
    try:
        value.decode("utf-8")
    except UnicodeDecodeError:
        return True
    return False


def _q(name: object) -> str:
    """``name`` as a quoted SQL identifier, any double quote in it doubled.

    The names come from the schema rather than from a request, but a table
    ``.recover`` or a hand edit left with a quote in its name would otherwise
    end the identifier early and make the whole scan fail.
    """
    return '"' + str(name).replace('"', '""') + '"'


def _plain_tables(conn: sqlite3.Connection) -> list[str]:
    """Ordinary app tables with a rowid: no virtual, FTS shadow or ``.recover`` debris tables.

    ``PRAGMA table_list`` gives each table's kind (``table``, ``virtual``,
    ``shadow``) and its ``WITHOUT ROWID`` flag from the schema itself, so a
    comment in a ``CREATE`` statement cannot hide a table from the scan.
    """
    tables = []
    for schema, name, kind, _ncol, without_rowid, _strict in conn.execute("PRAGMA table_list"):
        name = bytes(name).decode("utf-8", "replace")
        if bytes(schema) != b"main" or bytes(kind) != b"table" or without_rowid:
            continue
        if name.startswith(("sqlite_", RECOVER_DEBRIS)):
            continue
        tables.append(name)
    return sorted(tables)


def broken_rows(db_path: Path | None = None) -> dict[str, list[int]]:
    """``{table: [rowid, ...]}`` for every row ``.recover`` left broken.

    That is a row holding a TEXT value that is not UTF-8, or a vacancy whose
    ``collected_at`` does not start with a date.  Opens its own read-only connection
    with ``text_factory=bytes``, so nothing is decoded by the driver and the
    scan cannot fail on the very rows it is looking for.  Empty means sound.
    """
    path = db_path or get_settings().abs_db_path
    if not path.exists():
        return {}
    assert_safe_sqlite()
    runtime_guard.hold(path)
    conn = sqlite3.connect(read_only_uri(path.resolve()), uri=True, timeout=SCAN_BUSY_SECONDS)
    try:
        conn.text_factory = bytes
        found: dict[str, list[int]] = {}
        for table in _plain_tables(conn):
            columns = [bytes(r[1]).decode() for r in conn.execute(f"PRAGMA table_info({_q(table)})")]
            if not columns:
                continue
            # BLOBs come back as bytes too (encrypted secrets are BLOBs and are
            # rarely valid UTF-8), so only values stored as TEXT are checked.
            select = ", ".join(f"CASE WHEN typeof({_q(c)}) = 'text' THEN {_q(c)} END" for c in columns)
            bad = []
            for rowid, *values in conn.execute(f"SELECT rowid, {select} FROM {_q(table)}"):
                if any(_unreadable(value) for value in values):
                    bad.append(rowid)
            if table == REPAIRABLE:
                glued = {r[0] for r in conn.execute(f"SELECT rowid FROM vacancy WHERE {GLUED_VACANCY}")}
                bad = sorted(set(bad) | glued)
            if bad:
                found[table] = bad
        return found
    finally:
        conn.close()


def describe(found: dict[str, list[int]]) -> str:
    """One line for a log: ``vacancy: 30 rows`` per table, and what to do.

    ``--repair`` changes ``vacancy`` only, so it is named only when that table
    is listed; rows elsewhere need a decision by hand.
    """
    counts = ", ".join(
        f"{t}: {len(ids)} row{'' if len(ids) == 1 else 's'}" for t, ids in sorted(found.items())
    )
    steps = []
    if REPAIRABLE in found:
        steps.append(f"run python -m dreamjob.db.text_check --repair for {REPAIRABLE} "
                     "(rows it lists as skipped need a decision by hand)")
    if found.keys() - {REPAIRABLE}:
        steps.append("repair the other tables by hand")
    return (
        f"rows .recover left broken (text that is not UTF-8, or a vacancy with no "
        f"date) in {counts}; {'; '.join(steps)}"
    )


def _referenced(conn: sqlite3.Connection, rowids: list[int]) -> list[int]:
    """The rowids among ``rowids`` that any foreign key in the schema points to."""
    marks = ",".join("?" * len(rowids))
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    used: set[int] = set()
    for child in tables:
        for fk in conn.execute(f"PRAGMA foreign_key_list({_q(child)})").fetchall():
            # SQLite keeps the parent's name as the migration wrote it.
            if str(fk[2]).lower() != REPAIRABLE:
                continue
            column, target = fk[3], fk[4] or "id"
            used.update(
                r[0]
                for r in conn.execute(
                    f"SELECT DISTINCT v.rowid FROM vacancy v JOIN {_q(child)} c "
                    f"ON c.{_q(column)} = v.{_q(target)} WHERE v.rowid IN ({marks})",
                    rowids,
                )
            )
    return sorted(used)


def repair_vacancies(db_path: Path | None = None) -> dict[str, object]:
    """Delete the broken vacancies nothing uses, clear the unreadable cells of the rest.

    Returns ``{deleted, provenance_deleted, cleared, dedup_key_missing,
    skipped, other_tables, search_index_rebuilt}``: how many vacancies and
    provenance rows went, the
    rowids whose cells were cleared because another row points to them, those
    of them left without a ``dedup_key``, the rowids left alone (see the
    module docstring), and the row counts of every other table with broken
    rows (never touched here), and whether the search index had to be
    rebuilt (``None`` when it could not be checked).
    """
    found = broken_rows(db_path)
    other = {t: len(ids) for t, ids in found.items() if t != REPAIRABLE}
    cleared: list[int] = []
    no_key: list[int] = []
    skipped: list[int] = []
    glued_kept: list[int] = []
    doomed: list[int] = []
    ids: list[str] = []
    provenance_deleted = 0
    rebuilt = False
    if found.get(REPAIRABLE):
        with write_tx(db_path) as conn:
            info = conn.execute("PRAGMA table_info(vacancy)").fetchall()
            columns = [r[1] for r in info]
            not_null = {r[1] for r in info if r[3]}
            # SQLite's affinity rule: a declared type with CHAR, CLOB or TEXT
            # holds text.  Any other NOT NULL column (``confidence``) gets its
            # schema default rather than text in a numeric column.
            text_like = {
                r[1] for r in info if any(t in str(r[2]).upper() for t in ("CHAR", "CLOB", "TEXT"))
            }
            defaults = {
                r[1]: conn.execute(f"SELECT {r[4]}").fetchone()[0]
                for r in info
                if r[3] and r[1] not in text_like and r[4] is not None
            }
            select = ", ".join(
                f"CASE WHEN typeof({_q(c)}) = 'text' THEN CAST({_q(c)} AS BLOB) END" for c in columns
            )
            state: dict[int, tuple[dict[str, bytes], bool]] = {}
            for rowid in found[REPAIRABLE]:
                row = conn.execute(
                    f"SELECT {select}, {GLUED_VACANCY} FROM vacancy WHERE rowid = ?", (rowid,)
                ).fetchone()
                if row is None:
                    continue
                *cells, glued = row
                bad = {
                    col: bytes(value)
                    for col, value in zip(columns, cells, strict=True)
                    if value is not None and _unreadable(bytes(value))
                }
                if bad or glued:
                    state[rowid] = (bad, bool(glued))
            rowids = sorted(state)
            referenced = _referenced(conn, rowids) if rowids else []
            doomed = [r for r in rowids if r not in referenced]
            if doomed:
                marks = ",".join("?" * len(doomed))
                # The id itself may be unreadable: compare it inside SQLite and
                # read it back only as bytes, never through the text decoder.
                # A glued id can even be NULL (a TEXT primary key allows it).
                ids = [
                    f"rowid {rowid}" if raw is None else bytes(raw).decode("utf-8", "replace")
                    for rowid, raw in conn.execute(
                        f"SELECT rowid, CAST(id AS BLOB) FROM vacancy WHERE rowid IN ({marks})", doomed
                    )
                ]
                doomed_ids = f"(SELECT id FROM vacancy WHERE rowid IN ({marks}))"
                provenance_deleted = conn.execute(
                    f"DELETE FROM provenance WHERE entity_type = 'vacancy' AND entity_id IN {doomed_ids}",
                    doomed,
                ).rowcount
                conn.execute(
                    f"DELETE FROM embedding WHERE entity_type = 'vacancy' AND entity_id IN {doomed_ids}",
                    doomed,
                )
                conn.execute(f"DELETE FROM vacancy WHERE rowid IN ({marks})", doomed)
            for rowid in referenced:
                bad, glued = state[rowid]
                if "id" in bad or not bad:
                    skipped.append(rowid)
                    continue
                fixes: dict[str, object] = {}
                for col, value in bad.items():
                    if col not in not_null:
                        fixes[col] = None
                    elif col in text_like:
                        fixes[col] = value.decode("utf-8", "replace")
                    elif col in defaults:
                        fixes[col] = defaults[col]
                if len(fixes) < len(bad):  # a NOT NULL number with no default
                    skipped.append(rowid)
                    continue
                if glued:
                    # The offer was collected no later than the first
                    # opportunity made from it, so that date stands in.
                    # ``.recover`` may have broken the opportunity as well: read as
                    # bytes, and keep only a date that reads.
                    dates = [
                        bytes(r[0])
                        for r in conn.execute(
                            "SELECT CAST(o.created_at AS BLOB) FROM opportunity o JOIN vacancy v "
                            f"ON o.vacancy_id = v.id WHERE v.rowid = ? AND o.created_at GLOB {DATE_GLOB}",
                            (rowid,),
                        )
                    ]
                    first = min((d.decode() for d in dates if not _unreadable(d)), default=None)
                    if first is None:
                        skipped.append(rowid)
                        continue
                    fixes["collected_at"] = first
                assignments = ", ".join(f"{_q(c)} = ?" for c in fixes)
                conn.execute(
                    f"UPDATE vacancy SET {assignments} WHERE rowid = ?", (*fixes.values(), rowid)
                )
                cleared.append(rowid)
                if glued:
                    glued_kept.append(rowid)
                if "dedup_key" not in fixes:
                    continue
                if glued or DEDUP_INPUTS & fixes.keys():
                    no_key.append(rowid)
                    continue
                current = dict(conn.execute("SELECT * FROM vacancy WHERE rowid = ?", (rowid,)).fetchone())
                key = assign_dedup_key(current)
                taken = conn.execute(
                    "SELECT 1 FROM vacancy WHERE dedup_key = ? AND rowid != ?", (key, rowid)
                ).fetchone()
                if taken:
                    no_key.append(rowid)
                else:
                    conn.execute("UPDATE vacancy SET dedup_key = ? WHERE rowid = ?", (key, rowid))
        # Logged once the transaction has committed, never before.
        if ids:
            log.warning("Deleted broken vacancies: %s", ", ".join(ids))
        # Rows fixed since the scan leave nothing to report.
        if doomed or cleared or skipped:
            log.warning(
                "Deleted %d broken vacancies and %d provenance rows; cleared the unreadable cells "
                "of %d another row points to; left %d alone",
                len(doomed), provenance_deleted, len(cleared), len(skipped),
            )
        if glued_kept:
            # Once dated they leave the scan, yet their readable cells may come
            # from another offer: only a person can tell.
            log.warning(
                "Kept glued vacancies an opportunity points to; their readable text may "
                "belong to another offer, check by hand: rowids %s",
                ", ".join(map(str, glued_kept)),
            )
        if doomed or cleared:
            try:
                rebuilt = _check_search_index(db_path)
            except sqlite3.Error as exc:
                # The repair has committed; say the index is unchecked rather
                # than lose the result.
                log.error("The vacancy search index could not be checked after the repair: %s", exc)
                rebuilt = None
    return {"deleted": len(doomed), "provenance_deleted": provenance_deleted, "cleared": cleared,
            "dedup_key_missing": no_key, "skipped": skipped, "other_tables": other,
            "search_index_rebuilt": rebuilt}


def _check_search_index(db_path: Path | None) -> bool:
    """Rebuild ``vacancy_fts`` if the repair left it inconsistent; True when it did.

    A lock or any other operational error is raised, not taken for an
    inconsistent index.

    The index has external content: its delete and update triggers hand FTS5
    the row's old text, and FTS5 removes exactly the tokens of that text.  A
    glued row may have been indexed from other cells than the ones it holds,
    so deleting it can leave the index out of step with ``vacancy``.  Its
    ``integrity-check`` compares the two only when given a rank of 1 (without
    it, FTS5 checks the index against itself); a rebuild reads ``vacancy``
    again.
    """
    with write_tx(db_path) as conn:
        try:
            conn.execute("INSERT INTO vacancy_fts (vacancy_fts, rank) VALUES ('integrity-check', 1)")
            return False
        except sqlite3.OperationalError:
            raise
        except sqlite3.DatabaseError as exc:
            log.warning("The vacancy search index failed its check after the repair (%s); rebuilding it", exc)
            conn.execute("INSERT INTO vacancy_fts (vacancy_fts) VALUES ('rebuild')")
            return True


def main() -> int:  # pragma: no cover - thin CLI over the two functions above
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repair", action="store_true", help="repair the broken vacancies")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if args.repair:
        result = repair_vacancies()
        print(json.dumps(result))
        if result["skipped"]:
            # Running --repair again would change nothing for these.
            print(f"vacancy rows left alone, decide by hand: {result['skipped'][:50]}")
        # Non-zero while anything is left, so a script does not read a partial
        # repair as a full one.
        return 1 if broken_rows() else 0
    found = broken_rows()
    print(json.dumps({t: {"rows": len(ids), "rowids": ids[:50]} for t, ids in found.items()}))
    return 1 if found else 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
