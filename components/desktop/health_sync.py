"""Archive a mounted Health Sync export. Keep revisions and never propagate deletions."""

import argparse
import hashlib
import json
import os
import sqlite3
import tempfile
import time
from contextlib import closing
from pathlib import Path

EXTENSIONS = {".csv", ".tcx", ".gpx", ".fit", ".kml"}


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def inside(root, path):
    if path.is_symlink() or not path.resolve().is_relative_to(root):
        raise ValueError("Expected a path inside the selected directory")
    return path


def copy(source, dest, state, stat):
    """Write on the same volume, verify, then atomically replace the current copy."""
    with tempfile.NamedTemporaryFile(dir=state, delete=False) as stream:
        tmp = Path(stream.name)
    try:
        checksum = hashlib.sha256()
        with source.open("rb") as src, tmp.open("wb") as out:
            while chunk := src.read(1024 * 1024):
                checksum.update(chunk)
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
        value = checksum.hexdigest()
        if (
            tmp.stat().st_size != stat.st_size
            or source.stat().st_mtime_ns != stat.st_mtime_ns
            or digest(tmp) != value
        ):
            raise ValueError("Export changed during copy")
        previous = None
        if dest.exists():
            before = digest(dest)
            if before != value:
                history = inside(state, state / "health-revisions" / before[:2] / before)
                history.parent.mkdir(parents=True, exist_ok=True)
                if not history.exists():
                    os.link(dest, history)
                if digest(history) != before:
                    raise ValueError("Could not verify previous version")
                previous = before
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.utime(tmp, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        tmp.replace(dest)
        return value, previous
    finally:
        tmp.unlink(missing_ok=True)


def run(root, src):
    root = root.expanduser().resolve()
    src = src.expanduser().resolve()
    dst = inside(root, root / "Health" / "Health Sync")
    state = inside(root, root / "state")
    for folder in (dst.resolve(), state.resolve()):
        if folder.is_relative_to(src) or src.is_relative_to(folder):
            raise ValueError("Keep the archive and its state separate from the export")
    state.mkdir(parents=True, exist_ok=True)
    journal = state / "health-sync.json"

    def update(**data):
        with tempfile.NamedTemporaryFile("w", encoding="utf8", dir=state, delete=False) as f:
            json.dump(dict(time=int(time.time()), **data), f)
        Path(f.name).replace(journal)

    if not src.is_dir():
        update(phase="drive_offline")
        return 1
    candidates = [
        p
        for p in src.rglob("*")
        if p.suffix.lower() in EXTENSIONS
        and p.relative_to(src).parts[0].startswith("Health Sync ")
        and p.is_file()
        and not p.is_symlink()
        and p.resolve().is_relative_to(src)
    ]
    if not candidates:
        update(phase="empty")
        return 1
    info = dict(phase="sync", total=len(candidates), checked=0, copied=0, unchanged=0, versions=0, errors=0)
    update(**info)
    path = inside(state.resolve(), state / "health.sqlite")
    with closing(sqlite3.connect(path, timeout=30)) as db:
        db.executescript("""
          CREATE TABLE IF NOT EXISTS files(name TEXT PRIMARY KEY,bytes INTEGER,mtime INTEGER,sha256 TEXT,changed INTEGER);
          CREATE TABLE IF NOT EXISTS old(name TEXT,sha256 TEXT,changed INTEGER,PRIMARY KEY(name,sha256));
        """)
        for index, source in enumerate(candidates, 1):
            rel = source.relative_to(src)
            name = rel.as_posix()
            try:
                dest = inside(dst.resolve(), dst / rel)
                stat = source.stat()
                if not stat.st_size:
                    raise ValueError("Empty source")
                row = db.execute("SELECT bytes,mtime,sha256 FROM files WHERE name=?", (name,)).fetchone()
                if (
                    row
                    and row[:2] == (stat.st_size, stat.st_mtime_ns)
                    and dest.is_file()
                    and dest.stat().st_size == stat.st_size
                    and digest(dest) == row[2]
                ):
                    info["unchanged"] += 1
                else:
                    value, previous = copy(source, dest, state, stat)
                    now = int(time.time())
                    with db:
                        if previous:
                            db.execute("INSERT OR IGNORE INTO old VALUES(?,?,?)", (name, previous, now))
                            info["versions"] += 1
                        db.execute(
                            "INSERT OR REPLACE INTO files VALUES(?,?,?,?,?)",
                            (name, stat.st_size, stat.st_mtime_ns, value, now),
                        )
                    info["copied"] += 1
                info["checked"] += 1
            except (OSError, ValueError, sqlite3.Error) as exc:
                info["errors"] += 1
                info["last"] = type(exc).__name__
            if index % 20 == 0:
                update(**info)
        info["files"], info["bytes"] = db.execute("SELECT count(*),sum(bytes) FROM files").fetchone()
    info["phase"] = "review" if info["errors"] else "complete"
    update(**info)
    return int(bool(info["errors"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--source", required=True, type=Path)
    args = parser.parse_args()
    return run(args.root, args.source)


if __name__ == "__main__":
    raise SystemExit(main())
