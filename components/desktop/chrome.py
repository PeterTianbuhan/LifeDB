from __future__ import annotations

import argparse
import re
import shutil
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from lifedb.sources.browsing import ensure_schema

WEBKIT_EPOCH_US = 11644473600 * 1_000_000
SECRET_PARAMS = re.compile(
    r"^(code|token|access_token|id_token|refresh_token|auth|authuser_token|key|api_key|apikey|"
    r"password|passwd|pwd|secret|session|sessionid|sid|ticket|sig|signature|state|nonce|"
    r"otp|jwt|bearer|credential|x-amz-[a-z-]+)$",
    re.I,
)
# Subframe and manual-subframe navigations are page internals, not visits.
FRAME_TRANSITIONS = (3, 4)
TRANSITIONS = {
    0: "link",
    1: "typed",
    2: "bookmark",
    5: "generated",
    6: "start_page",
    7: "form",
    8: "reload",
    9: "keyword",
    10: "keyword_generated",
}


def chrome_time(us: int) -> str | None:
    if not us:
        return None
    return (
        datetime.fromtimestamp((us - WEBKIT_EPOCH_US) / 1_000_000, timezone.utc)
        .astimezone(timezone(timedelta(hours=8)))
        .isoformat(timespec="seconds")
    )


def scrub_url(url: str) -> str:
    try:
        parts = urlsplit(url)
    except ValueError:
        return "[invalid URL]"
    if parts.query:
        pairs = [
            (k, "REDACTED" if SECRET_PARAMS.match(k) else v)
            for k, v in parse_qsl(parts.query, keep_blank_values=True)
        ]
        parts = parts._replace(query=urlencode(pairs, safe=":/"))
    if parts.fragment and re.search(r"(token|code|secret|password|key)=", parts.fragment, re.I):
        parts = parts._replace(fragment="REDACTED")
    if parts.username is not None or parts.password is not None:
        parts = parts._replace(netloc=parts.hostname or "")
    return urlunsplit(parts)[:2048]


def sync_devices(profile_dir: Path) -> dict[str, tuple[str, str]]:
    """Sync cache GUID -> (device name, OS) from Chrome's device_info LevelDB records.
    Best effort: a missing or changed format only leaves GUIDs unnamed."""
    found: dict[str, tuple[str, str]] = {}
    store = profile_dir / "Sync Data" / "LevelDB"
    if not store.is_dir():
        return found
    # The "device_info-" key prefix is often a compressed back-reference in .ldb files,
    # so match on "dt-<24-char base64 GUID>" alone.
    record = re.compile(rb"dt-([A-Za-z0-9+/]{22}==)(.{0,400})", re.S)
    for path in sorted(store.glob("*")):
        if path.suffix not in (".ldb", ".log"):
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        for match in record.finditer(data):
            guid, tail = match.group(1).decode(), match.group(2)
            strings = [s.decode("utf-8", "replace") for s in re.findall(rb"[\x20-\x7e]{4,}", tail)]
            name = next(
                (
                    s
                    for s in strings
                    if not s.startswith(("Chrome", "device_info")) and not s.startswith(guid[:8])
                ),
                None,
            )
            os_name = next(
                (
                    m.group(1)
                    for s in strings
                    if (
                        m := re.search(
                            r"\b(WIN|MAC|LINUX|ANDROID-PHONE|ANDROID-TABLET|IOS-PHONE|IOS-TABLET|CROS)\b", s
                        )
                    )
                ),
                "",
            )
            # A real device_info record names the OS; other "dt-" matches are noise.
            if name and os_name:
                found[guid] = (name.strip()[:80], os_name.lower())
    return found


def profiles(root: Path) -> list[Path]:
    return sorted(
        p
        for p in root.glob("*")
        if (p / "History").is_file() and (p.name == "Default" or p.name.startswith("Profile "))
    )


def collect(database: Path, root: Path) -> dict[str, Any]:
    database.parent.mkdir(parents=True, exist_ok=True)
    summary: dict[str, Any] = {"profiles": {}}
    with closing(sqlite3.connect(database)) as target:
        ensure_schema(target)
        for profile_dir in profiles(root):
            profile = profile_dir.name
            devices = sync_devices(profile_dir)
            with tempfile.TemporaryDirectory() as temp:
                # Chrome holds History open; read a copy (with its journal if present).
                copy = Path(temp) / "History"
                shutil.copy2(profile_dir / "History", copy)
                for suffix in ("-journal", "-wal"):
                    if (profile_dir / ("History" + suffix)).exists():
                        shutil.copy2(profile_dir / ("History" + suffix), Path(temp) / ("History" + suffix))
                with closing(sqlite3.connect(f"file:{copy.as_posix()}?mode=ro", uri=True)) as source:
                    row = target.execute(
                        "SELECT last_visit_id FROM collections WHERE profile=?", (profile,)
                    ).fetchone()
                    last = row[0] if row else 0
                    rows = source.execute(
                        f"""
                        SELECT v.id, v.visit_time, u.url, u.title, v.transition, v.visit_duration,
                               COALESCE(v.originator_cache_guid,''), k.term
                        FROM visits v JOIN urls u ON u.id=v.url
                        LEFT JOIN keyword_search_terms k ON k.url_id=u.id
                        WHERE v.id>? AND (v.transition & 255) NOT IN ({",".join("?" for _ in FRAME_TRANSITIONS)})
                        GROUP BY v.id ORDER BY v.id""",
                        (last, *FRAME_TRANSITIONS),
                    ).fetchall()
                    earliest = source.execute("SELECT MIN(visit_time) FROM visits").fetchone()[0]
                    newest = source.execute("SELECT MAX(id) FROM visits").fetchone()[0] or last
            with target:
                for guid, (name, kind) in devices.items():
                    target.execute(
                        "INSERT INTO devices VALUES(?,?,?) ON CONFLICT(guid) DO UPDATE SET name=excluded.name, kind=excluded.kind",
                        (guid, name, kind),
                    )
                target.executemany(
                    "INSERT OR IGNORE INTO visits VALUES(?,?,?,?,?,?,?,?,?,?)",
                    [
                        (
                            profile,
                            vid,
                            chrome_time(when),
                            (clean_url := scrub_url(url)),
                            (title or "")[:500] or None,
                            (urlsplit(clean_url).hostname or "").lower() or None,
                            guid or "local",
                            TRANSITIONS.get(transition & 255, str(transition & 255)),
                            round(duration / 1_000_000) if duration else None,
                            term,
                        )
                        for vid, when, url, title, transition, duration, guid, term in rows
                    ],
                )
                target.execute(
                    "INSERT INTO collections VALUES(?,?,?,?) ON CONFLICT(profile) DO UPDATE SET "
                    "collected_at=excluded.collected_at, last_visit_id=excluded.last_visit_id, earliest_in_source=excluded.earliest_in_source",
                    (
                        profile,
                        datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds"),
                        newest,
                        chrome_time(earliest or 0),
                    ),
                )
            summary["profiles"][profile] = {"new_visits": len(rows), "devices": len(devices)}
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("profiles", type=Path)
    parser.add_argument("directory", type=Path)
    opts = parser.parse_args()
    print(collect(opts.directory / "browsing.sqlite", opts.profiles))
