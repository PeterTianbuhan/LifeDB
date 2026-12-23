"""One-way USB import of complete items visible in the owner's Android MediaStore."""

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import tarfile
import time
from datetime import datetime, timezone
from pathlib import Path


def version(kind, mid, size, mtime):
    return f"{kind}-{mid}-{size}-{mtime}"


def safe(part):
    part = re.sub(r'[\\<>:"|?*\x00-\x1f]', "_", part).rstrip(" .")
    if not part or re.match(r"(?i)^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\.|$)", part):
        part = "_" + part
    return part[:96].rstrip(" .") or "_"


def connect(root):
    db = sqlite3.connect(root / "state" / "album.sqlite", timeout=30)
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='media_snapshot'").fetchone():
        db.close()
        raise ValueError("Keep the USB archive separate from the metadata snapshot")
    db.execute("""CREATE TABLE IF NOT EXISTS photos(
      version TEXT PRIMARY KEY, kind TEXT, media_id INTEGER, size INTEGER, modified INTEGER,
      original TEXT, saved TEXT UNIQUE, sha256 TEXT, imported TEXT)""")
    db.commit()
    return db


def complete(root, db, key, size):
    r = db.execute("SELECT saved FROM photos WHERE version=?", (key,)).fetchone()
    if not r:
        return False
    f = root / r[0]
    return f.is_file() and f.stat().st_size == size


def store(root, db, row, stage, checksum):
    kind, mid, size, stamp, name = row
    key = version(*row[:4])
    if not re.fullmatch("[a-f0-9]{64}", checksum) or stage.stat().st_size != size:
        raise ValueError("size")
    with stage.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != checksum:
            raise ValueError("checksum")
    seg = name.split("/")
    if (
        any(t in ("", ".", "..") for t in seg)
        or len(seg) > 24
        or not re.search(
            r"(?i)\.(?:jpg|jpeg|png|gif|bmp|heic|heif|wbmp|avif|webp|dng|tif|tiff|3gp|mp4|webm|avi|mkv|mov|m4v|mpg|mpeg|ts|3gpp|flv|wmv|m2ts|mts)$",
            name,
        )
    ):
        raise ValueError("media path")
    dest = root / "Album"
    for part in seg[:-1]:
        if len(str(dest)) + len(part) > 135:
            break
        dest /= safe(part)
    ext = Path(seg[-1]).suffix.lower()
    dest /= safe(Path(seg[-1]).stem) + ext
    if not dest.resolve().is_relative_to(root.resolve() / "Album"):
        raise ValueError("outside album")
    dest.parent.mkdir(parents=True, exist_ok=True)
    for i in range(100):
        path = dest if not i else dest.with_name(dest.stem + "~" + str(mid) + "-" + str(i) + ext)
        if path.exists():
            if path.is_symlink() or not path.is_file() or path.stat().st_size != size:
                continue
            if db.execute(
                "select 1 from photos where saved=? and version!=?", (path.relative_to(root).as_posix(), key)
            ).fetchone():
                continue
            with path.open("rb") as f:
                if hashlib.file_digest(f, "sha256").hexdigest() != checksum:
                    continue
        else:
            os.utime(stage, (time.time(), stamp))
            os.link(stage, path)
        with db:
            db.execute(
                """INSERT INTO photos VALUES(?,?,?,?,?,?,?,?,?)
               ON CONFLICT(version) DO UPDATE SET saved=excluded.saved, sha256=excluded.sha256, imported=excluded.imported""",
                (
                    key,
                    *row,
                    path.relative_to(root).as_posix(),
                    checksum,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
        stage.unlink(missing_ok=True)
        return
    raise FileExistsError("duplicate name")


def listing(adb):
    items = []
    for kind in ("images", "video"):
        data = subprocess.check_output(
            adb
            + [
                "content query --uri content://media/external_primary/"
                + kind
                + "/media --projection _id:_size:date_modified:is_pending:is_trashed:_data"
            ],
            timeout=90,
        ).decode()
        for line in data.splitlines():
            if "is_pending=0, is_trashed=0" not in line:
                continue
            r = re.fullmatch(
                r"Row: \d+ _id=(\d+), _size=(\d+), date_modified=(\d+), is_pending=0, is_trashed=0, _data=/storage/emulated/0/(.+)",
                line,
            )
            if not r:
                raise ValueError("media row")
            mid, size, stamp, name = r.groups()
            if int(size) > 0 and all(p not in ("", ".", "..") for p in name.split("/")):
                items.append((kind, int(mid), int(size), int(stamp), name))
    if not items:
        raise ValueError("no album access")
    return items


def main(*, expected_device=None):
    a = argparse.ArgumentParser()
    a.add_argument("--root", type=Path, required=True)
    a.add_argument("--adb", required=True)
    a.add_argument("--serial", required=True)
    args = a.parse_args()
    root = args.root.resolve(strict=True)
    adb = [args.adb, "-s", args.serial, "exec-out"]
    if not args.serial.strip():
        raise ValueError("Explicit ADB serial required")
    if expected_device is not None:
        actual = subprocess.check_output(adb + ["getprop ro.product.device"], timeout=15).strip()
        if actual != expected_device:
            raise ValueError("Unexpected Android device")
    if subprocess.check_output(adb + ["getprop ro.bootmode"], timeout=10).strip() == b"recovery":
        raise ValueError()
    (root / "state").mkdir(exist_ok=True)
    db = connect(root)
    journal = root / "state/album-import.json"
    stage = root / "state/album-USB.part"
    items = listing(adb)
    total = sum(r[2] for r in items)
    pending = [r for r in items if not complete(root, db, version(*r[:4]), r[2])]
    info = dict(
        started=int(time.time()),
        total=len(items),
        bytes=total,
        verified=len(items) - len(pending),
        verified_bytes=total - sum(r[2] for r in pending),
        errors=0,
        phase="copying",
    )

    def save():
        info["updated"] = int(time.time())
        tmp = journal.with_suffix(".tmp")
        tmp.write_text(json.dumps(info), "utf-8")
        tmp.replace(journal)

    save()
    if total - info["verified_bytes"] + 2**32 > shutil.disk_usage(root).free:
        raise RuntimeError("space")

    def batch(rows):
        files = " ".join(shlex.quote("./" + r[-1]) for r in rows)
        base = "cd /storage/emulated/0 && "
        sums = subprocess.check_output(adb + [base + "sha256sum " + files], timeout=300).splitlines()
        if len(sums) != len(rows):
            raise ValueError("source digest")
        proc = subprocess.Popen(
            adb + [base + "tar -cf - " + files], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
        )
        try:
            with tarfile.open(mode="r|", fileobj=proc.stdout, bufsize=1024 * 1024) as t:
                for row, line in zip(rows, sums):
                    member = t.next()
                    if (
                        member is None
                        or not member.isfile()
                        or member.size != row[2]
                        or member.name.removeprefix("./") != row[-1]
                    ):
                        raise ValueError("source changed")
                    with t.extractfile(member) as src, stage.open("wb") as dest:
                        shutil.copyfileobj(src, dest, 1024 * 1024)
                        dest.flush()
                        os.fsync(dest.fileno())
                    store(root, db, row, stage, line[:64].decode("ascii"))
                    info["verified"] += 1
                    info["verified_bytes"] += row[2]
                    if info["verified"] % 20 == 0:
                        save()
            save()
        finally:
            proc.stdout.close()
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=10)

    def transfer(group):
        try:
            batch(group)
        except Exception as exc:
            info["last_issue"] = (
                type(exc).__name__ + " " + str(exc)[:50] if type(exc) is ValueError else type(exc).__name__
            )
            save()
            if subprocess.run(
                [args.adb, "-s", args.serial, "get-state"], capture_output=True, timeout=12
            ).returncode:
                info["phase"] = "unplugged"
                save()
                raise
            for row in group:
                if complete(root, db, version(*row[:4]), row[2]):
                    continue
                try:
                    batch([row])
                except Exception as error:
                    info["errors"] += 1
                    info["last_issue"] = (
                        type(error).__name__ + " " + str(error)[:50]
                        if type(error) is ValueError
                        else type(error).__name__
                    )
                    save()
                    if not info["verified"] and info["errors"] >= 3:
                        raise

    group = []
    length = 0
    size = 0
    for r in pending:
        n = len(shlex.quote(r[-1]).encode()) + 4
        if group and (length + n > 3200 or size + r[2] > 256 * 2**20 or len(group) >= 40):
            transfer(group)
            group = []
            length = 0
            size = 0
        group.append(r)
        length += n
        size += r[2]
    if group:
        transfer(group)
    info["phase"] = "complete" if info["verified"] == len(items) else "review"
    save()
    db.close()


if __name__ == "__main__":
    main()
