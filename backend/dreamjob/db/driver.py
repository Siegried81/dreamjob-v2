"""The SQLite driver every module uses: ``from dreamjob.db.driver import sqlite3``.

Python's own ``sqlite3`` links whatever SQLite the interpreter was built with.
The Windows build of Python 3.14.7 ships SQLite 3.50.4, which carries the
WAL-reset bug (every release from 3.7.0 to 3.51.2, fixed in 3.51.3): when a
checkpoint and a write transaction on two connections race, pages are lost
and the file is corrupt, with no error at the time.  This application has
the shape that can trigger it: WAL mode, one connection per thread, a
scheduler process on the same file, and checkpoints run while the API serves.

``sqlean.py`` is the same DB-API module built against a current SQLite, with
FTS5 enabled.  It is a required dependency rather than an optional one: a
silent fall back to the stdlib module would bring the corruption back without
anybody noticing.

Everything goes through this one module because the exception classes belong
to the driver: an ``except sqlite3.IntegrityError`` written against the stdlib
does not catch the error sqlean raises.
"""

from __future__ import annotations

import sqlean as sqlite3

#: First SQLite release with the WAL-reset fix.
MIN_SAFE_SQLITE = (3, 51, 3)


def assert_safe_sqlite() -> None:
    """Refuse to open the database on an SQLite that can corrupt it.

    Raised, not logged: a pinned-down or swapped driver would otherwise run
    and corrupt the file again, and the corruption only shows up hours later.
    """
    if sqlite3.sqlite_version_info < MIN_SAFE_SQLITE:
        raise RuntimeError(
            f"SQLite {sqlite3.sqlite_version} has the WAL-reset corruption bug; "
            f"{'.'.join(map(str, MIN_SAFE_SQLITE))} or later is required "
            "(pip install -r requirements.txt)."
        )


__all__ = ["MIN_SAFE_SQLITE", "assert_safe_sqlite", "sqlite3"]
