"""A daily, verified, compressed copy of the database.

A backup copied from a file that is already damaged saves nothing.  Each copy made here is checked with ``quick_check`` before it may
replace an older one: a corrupt source gives a failed run and leaves the last
good copies alone.

The copy goes through SQLite's backup API, never a file copy: that is the only
way to get a consistent snapshot while the app keeps writing to the WAL.  It is
then gzipped (stdlib, so it runs on the image's Python too): a 754 MB
database gave a 204 MB file in about 25 seconds.  Only ``keep`` copies
are kept, two by default, so the folder stays around 400 MB.

An external tool (DB Browser, the sqlite3 CLI) must never open the live file
while the app runs, least of all from the other side of the Docker boundary.
``--extract`` turns a backup back into a plain ``.db`` to open instead.

    python -m dreamjob.db.backup                      # make one now
    python -m dreamjob.db.backup --extract FILE.gz    # FILE.db next to it
"""

from __future__ import annotations

import argparse
import gzip
import logging
import os
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dreamjob.config import get_settings
from dreamjob.db.connection import get_connection
from dreamjob.db.driver import sqlite3

log = logging.getLogger("dreamjob.db.backup")

PREFIX = "dreamjob-"
SUFFIX = ".db.gz"


def backup_dir() -> Path:
    """``data/backups``: on the host either way, since ``data/`` is the mount."""
    return get_settings().abs_data_dir / "backups"


def backups(folder: Path | None = None) -> list[Path]:
    """The finished backups, oldest first (the timestamp in the name sorts)."""
    folder = folder or backup_dir()
    return sorted(folder.glob(f"{PREFIX}*{SUFFIX}"))


def make_backup(
    db_path: Path | None = None, folder: Path | None = None, keep: int | None = None
) -> dict[str, Any]:
    """Snapshot, verify, compress, then drop all but the newest ``keep`` copies.

    Raises ``RuntimeError`` when the snapshot fails ``quick_check``, after
    deleting it, so a damaged copy can never push out a good one.
    """
    settings = get_settings()
    folder = folder or backup_dir()
    keep = max(1, keep if keep is not None else settings.db_backup_keep)
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    snapshot = folder / f"{PREFIX}{stamp}.db.partial"
    final = folder / f"{PREFIX}{stamp}{SUFFIX}"
    packing = final.with_name(final.name + ".partial")
    try:
        target = sqlite3.connect(snapshot)
        try:
            # One step: copied in slices, SQLite restarts the copy whenever
            # another connection writes in between, and this app always has
            # one writing.  The single step holds a read snapshot for about
            # 3 s on a 754 MB file; WAL writers are not blocked by it.
            get_connection(db_path).backup(target)
            verdict = target.execute("PRAGMA quick_check").fetchone()[0]
        finally:
            target.close()
        if verdict != "ok":
            raise RuntimeError(f"the snapshot fails quick_check, no backup kept: {verdict}")
        with snapshot.open("rb") as raw, gzip.open(packing, "wb", compresslevel=6) as packed:
            shutil.copyfileobj(raw, packed, 1 << 20)
        os.replace(packing, final)
    finally:
        snapshot.unlink(missing_ok=True)
        packing.unlink(missing_ok=True)
    removed = [old.name for old in backups(folder)[:-keep]]
    for name in removed:
        (folder / name).unlink(missing_ok=True)
    size = final.stat().st_size
    log.info("Database backup %s written (%d MB), removed %s", final.name, size >> 20, removed)
    return {"file": final.name, "mb": size >> 20, "removed": len(removed)}


def extract(archive: Path, out: Path | None = None) -> Path:
    """Unpack a backup into a plain ``.db`` an external tool can open safely."""
    out = out or archive.with_name(archive.name.removesuffix(".gz"))
    if out.exists():
        raise FileExistsError(f"{out} already exists; pick another name")
    with gzip.open(archive, "rb") as packed, out.open("wb") as raw:
        shutil.copyfileobj(packed, raw, 1 << 20)
    return out


def main() -> int:  # pragma: no cover - thin CLI over the two functions above
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--extract", type=Path, help="unpack this backup into a .db and exit")
    parser.add_argument("--out", type=Path, help="where --extract writes the .db")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if args.extract:
        print(extract(args.extract, args.out))
        return 0
    print(make_backup())
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
