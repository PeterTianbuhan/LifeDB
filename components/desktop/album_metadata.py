"""Read MediaStore fields alone, or annotate an existing USB archive."""

import argparse
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

from .album_usb import version

COLUMNS = "_id:_size:date_modified:is_pending:is_trashed:datetaken:date_added:width:height:orientation:duration:is_favorite:mime_type:bucket_id:generation_modified"


def records(adb):
    for kind in ("images", "video"):
        query = f"content query --uri content://media/external_primary/{kind}/media --projection {COLUMNS}"
        data = subprocess.check_output([*adb, query], timeout=90).decode()
        for line in data.splitlines():
            if not line.strip() or line.strip() == "No result found.":
                continue
            if not line.startswith("Row: "):
                raise ValueError("Could not read MediaStore")
            fields = dict(pair.split("=", 1) for pair in line.split(" ", 2)[2].split(", "))
            if fields["is_pending"] != "0" or fields["is_trashed"] != "0":
                continue
            mid, size, mtime = (int(fields[k]) for k in ("_id", "_size", "date_modified"))
            if size > 0:
                values = [None if fields[k] == "NULL" else fields[k] for k in COLUMNS.split(":")[5:]]
                yield (version(kind, mid, size, mtime), kind, size, *values)


def schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS media_metadata (
        version TEXT PRIMARY KEY, taken_ms INTEGER, added_s INTEGER, width INTEGER, height INTEGER,
        orientation INTEGER,duration_ms INTEGER, favorite INTEGER,mime TEXT,bucket_id TEXT,generation INTEGER)""")


def write_meta(db,key,info):
    if len(info)!=10:
        raise ValueError("Expected ten MediaStore fields")
    db.execute("INSERT OR REPLACE INTO media_metadata VALUES (?,?,?,?,?,?,?,?,?,?,?)",(key,*info))


def save(path, rows, *, archive=False):
    if path.is_symlink() or (archive and not path.is_file()):
        raise ValueError("Expected a local album index")
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        columns = {r[1] for r in db.execute("PRAGMA table_info(photos)")}
        if archive:
            if not {"saved", "sha256"} <= columns:
                raise ValueError("Expected a USB archive")
        else:
            if (
                columns
                and not db.execute("SELECT 1 FROM sqlite_master WHERE name='media_snapshot'").fetchone()
            ):
                raise ValueError("Choose a separate data directory for the metadata snapshot")
            db.execute(
                "CREATE TABLE IF NOT EXISTS media_snapshot (version TEXT PRIMARY KEY,kind TEXT,size INTEGER)"
            )
            db.execute("CREATE VIEW IF NOT EXISTS photos AS SELECT * FROM media_snapshot")
            db.execute("DELETE FROM media_snapshot")
        schema(db)
        if not archive:
            db.execute("DELETE FROM media_metadata")
        count = 0
        for key, kind, size, *info in rows:
            if not archive:
                db.execute("INSERT INTO media_snapshot VALUES (?,?,?)", (key, kind, size))
            write_meta(db,key,info)
            count += 1
        if not count:
            raise ValueError("No visible media. Keeping the previous snapshot.")
        return count


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    target = cli.add_mutually_exclusive_group(required=True)
    target.add_argument("--data", type=Path, help="Metadata only, in its own index directory")
    target.add_argument("--archive", type=Path, help="Root of an existing album_usb archive")
    cli.add_argument("--adb", default="adb")
    cli.add_argument("--serial", required=True)
    args = cli.parse_args()
    if not args.serial.strip():
        cli.error("Explicit serial required")
    path = (args.data or args.archive / "state") / "album.sqlite"
    print(save(path, records([args.adb, "-s", args.serial, "exec-out"]), archive=args.archive is not None))
