from __future__ import annotations

import base64
import hashlib
import json
import math
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from ..mcp_common import (
    LOCAL_TZ,
    decode_cursor,
    encode_cursor,
    int_arg,
    like,
    normalized_time,
    scope_hash,
    string_arg,
)

MAX_ACCURACY_M = 200
STAY_RADIUS_M = 150
STAY_MIN_MS = 5 * 60_000
FIX_GAP_MS = 20 * 60_000  # a silence longer than this between fixes is a gap, not a stay
SCREEN_ON_CAP_MS = 3 * 3600_000  # an "on" with no later "off" (phone died) counts at most this long
PLACE_MERGE_M = 200
PLACE_MIN_MINUTES = 60
MAX_LIMIT = 100
STALE_MS = 3 * 3600_000

DEVICE_VIEWS = {
    "apps": ("app", "state"),
    "battery": ("percent", "charging", "plugged", "temp_c"),
    "network": ("transport", "vpn", "metered", "validated"),
    "display": ("state",),
}
DATA_TABLES = {
    "apps": "t INTEGER NOT NULL, app TEXT NOT NULL, state TEXT NOT NULL",
    "battery": "t INTEGER NOT NULL, percent INTEGER, charging INTEGER, plugged INTEGER, temp_c REAL",
    "network": "t INTEGER NOT NULL, transport TEXT, vpn INTEGER, metered INTEGER, validated INTEGER",
    "display": "t INTEGER NOT NULL, state TEXT",
    "locations": "t INTEGER NOT NULL, lat REAL NOT NULL, lon REAL NOT NULL, acc REAL",
    "steps": "t INTEGER NOT NULL, total INTEGER NOT NULL",
    "screen": "t INTEGER NOT NULL, state TEXT NOT NULL",
    "minutes": "t INTEGER NOT NULL, std REAL",
    "notices": "t INTEGER NOT NULL, app TEXT, title TEXT, text TEXT",
    "notes": "t INTEGER NOT NULL, kind TEXT NOT NULL, detail TEXT",
    "speech": "t INTEGER NOT NULL, text TEXT NOT NULL",
}
NOTE_NAMES = {"mark": "手动标记", "start": "开始记录", "stop": "停止记录", "microphone": "麦克风异常"}
AMOUNT_RE = re.compile(r"[¥￥]\s*(\d[\d,]*(?:\.\d{1,2})?)|(\d[\d,]*(?:\.\d{1,2})?)\s*元")


# ---- collection ----


def number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def event_row(event: dict) -> tuple[str, tuple] | None:
    kind, t = event.get("type"), event.get("t")
    if not number(t):
        return None
    t = int(t)
    if kind == "app_state":
        state, app = event.get("state"), event.get("app")
        if state == "reset":
            return "apps", (t, "", state)
        if (
            state in ("resume", "pause")
            and isinstance(app, str)
            and re.fullmatch(r"[A-Za-z0-9_.]{1,255}", app)
        ):
            return "apps", (t, app, state)
    if kind == "battery" and number(event.get("percent")) and 0 <= event["percent"] <= 100:
        return "battery", (
            t,
            int(event["percent"]),
            event.get("charging") if isinstance(event.get("charging"), bool) else None,
            event.get("plugged") if number(event.get("plugged")) else None,
            event.get("temp_c") if number(event.get("temp_c")) else None,
        )
    if kind == "network" and event.get("transport") in ("wifi", "cellular", "ethernet", "offline", "other"):
        return "network", (
            t,
            event["transport"],
            *(
                event.get(x) if isinstance(event.get(x), bool) else None
                for x in ("vpn", "metered", "validated")
            ),
        )
    if kind == "screen" and event.get("state") == "unlock":
        return "display", (t, "unlock")
    if kind == "location" and number(event.get("lat")) and number(event.get("lon")):
        return "locations", (
            t,
            float(event["lat"]),
            float(event["lon"]),
            event.get("acc") if number(event.get("acc")) else None,
        )
    if kind == "steps" and number(event.get("total")):
        return "steps", (t, int(event["total"]))
    if kind == "screen" and event.get("state") in ("on", "off"):
        return "screen", (t, event["state"])
    if kind == "motion":
        return "minutes", (t, event.get("std") if number(event.get("std")) else None)
    if kind == "payment_notice":
        return "notices", (
            t,
            str(event.get("app") or ""),
            str(event.get("title") or ""),
            str(event.get("text") or ""),
        )
    if kind == "mark":
        return "notes", (t, "mark", None)
    if kind == "service_start":
        return "notes", (t, "start", "after reboot" if event.get("restarted") else None)
    if kind == "service_stop":
        return "notes", (t, "stop", str(event.get("reason") or "") or None)
    if kind == "microphone" and event.get("state") != "ok":
        return "notes", (t, "microphone", str(event.get("state")))
    return None


def read_hour(directory: Path) -> dict[str, list[tuple]]:
    rows: dict[str, list[tuple]] = {table: [] for table in DATA_TABLES}
    for path in sorted(directory.glob("events-*.jsonl")):
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue  # half-written last line
                if isinstance(event, dict) and (row := event_row(event)):
                    rows[row[0]].append(row[1])
                    if row[0] == "screen":
                        rows["display"].append(row[1])
    for table in DEVICE_VIEWS:
        rows[table] = list(dict.fromkeys(rows[table]))
    for path in sorted(directory.glob("speech-*.json")):
        try:
            speech = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(speech, dict) or not speech.get("text"):
            continue
        for line in speech.get("segments") or [{"t": speech.get("t"), "text": speech["text"]}]:
            text = str(line.get("text") or "").strip()
            if text and number(line.get("t")):
                rows["speech"].append((int(line["t"]), text))
    return rows


def signature(directory: Path) -> str:
    digest = hashlib.blake2b(b"device-v1", digest_size=12)
    for path in sorted(directory.iterdir()):
        stat = path.stat()
        digest.update(f"{path.name}|{stat.st_size}|{stat.st_mtime_ns}\n".encode())
    return digest.hexdigest()


def ensure_schema(db: sqlite3.Connection) -> None:
    statements = [
        "CREATE TABLE IF NOT EXISTS hours(hour TEXT PRIMARY KEY, signature TEXT NOT NULL)",
        "CREATE TABLE IF NOT EXISTS places(place_id INTEGER PRIMARY KEY, name TEXT NOT NULL, lat REAL NOT NULL, "
        "lon REAL NOT NULL, radius_m REAL NOT NULL, minutes INTEGER NOT NULL, named INTEGER NOT NULL)",
        "CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    ]
    for table, columns in DATA_TABLES.items():
        statements += [
            f"CREATE TABLE IF NOT EXISTS {table}(hour TEXT NOT NULL, {columns})",
            f"CREATE INDEX IF NOT EXISTS {table}_t ON {table}(t)",
            f"CREATE INDEX IF NOT EXISTS {table}_hour ON {table}(hour)",
        ]
    db.executescript(";\n".join(statements) + ";")


def named_places(source: Path) -> list[dict]:
    try:
        places = json.loads((source / "places.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    return (
        [
            p
            for p in places
            if isinstance(p, dict)
            and isinstance(p.get("name"), str)
            and number(p.get("lat"))
            and number(p.get("lon"))
        ]
        if isinstance(places, list)
        else []
    )


def collect(database: Path, source: Path) -> dict[str, Any]:
    derived = source / "derived"
    if not derived.is_dir():
        raise OSError(f"{derived} is not readable")
    database.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(database)) as db:
        ensure_schema(db)
        known = dict(db.execute("SELECT hour, signature FROM hours"))
        seen, changed = set(), 0
        for day in sorted(derived.glob("????-??-??")):
            for directory in sorted(day.glob("[0-2][0-9]")):
                key = f"{day.name} {directory.name}"
                seen.add(key)
                current = signature(directory)
                if known.get(key) == current:
                    continue
                rows = read_hour(directory)
                with db:
                    for table, values in rows.items():
                        db.execute(f"DELETE FROM {table} WHERE hour=?", (key,))
                        width = DATA_TABLES[table].count(",") + 2
                        db.executemany(
                            f"INSERT INTO {table} VALUES({','.join('?' * width)})",
                            [(key, *v) for v in values],
                        )
                    db.execute("INSERT OR REPLACE INTO hours VALUES(?,?)", (key, current))
                changed += 1
        removed = set(known) - seen
        with db:
            for key in removed:
                for table in (*DATA_TABLES, "hours"):
                    db.execute(f"DELETE FROM {table} WHERE hour=?", (key,))
            names = json.dumps(named_places(source), ensure_ascii=False, sort_keys=True)
            old_names = (db.execute("SELECT value FROM meta WHERE key='named_places'").fetchone() or [None])[
                0
            ]
            if changed or removed or names != old_names:
                rebuild_places(db, json.loads(names))
                db.execute("INSERT OR REPLACE INTO meta VALUES('named_places', ?)", (names,))
            db.execute(
                "INSERT OR REPLACE INTO meta VALUES('collected_at', ?)",
                (datetime.now(LOCAL_TZ).isoformat(timespec="seconds"),),
            )
        return {"hours_read": changed, "hours_removed": len(removed), "hours_total": len(seen)}


# ---- places and stays ----


def distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    h = (
        math.sin((p2 - p1) / 2) ** 2
        + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    )
    return 2 * 6_371_000 * math.asin(math.sqrt(h))


def fixes(
    db: sqlite3.Connection, start: int | None = None, end: int | None = None
) -> list[tuple[int, float, float]]:
    clauses, params = ["(acc IS NULL OR acc <= ?)"], [MAX_ACCURACY_M]
    if start is not None:
        # The last fix before the window says where the window starts.
        clauses.append(
            "t >= COALESCE((SELECT MAX(t) FROM locations WHERE t < ? AND (acc IS NULL OR acc <= ?)), ?)"
        )
        params += [start, MAX_ACCURACY_M, start]
    if end is not None:
        clauses.append("t < ?")
        params.append(end)
    return db.execute(
        f"SELECT t, lat, lon FROM locations WHERE {' AND '.join(clauses)} ORDER BY t", params
    ).fetchall()


def segments(points: list[tuple[int, float, float]]) -> list[dict]:
    """Consecutive fixes near the first fix of a cluster form one cluster; long ones are stays."""
    clusters: list[list[tuple[int, float, float]]] = []
    for point in points:
        if (
            clusters
            and distance_m(clusters[-1][0][1], clusters[-1][0][2], point[1], point[2]) <= STAY_RADIUS_M
        ):
            clusters[-1].append(point)
        else:
            clusters.append([point])
    result = []
    for index, cluster in enumerate(clusters):
        last = cluster[-1][0]
        following = clusters[index + 1][0][0] if index + 1 < len(clusters) else None
        end = following if following is not None and following - last <= FIX_GAP_MS else last
        lat = sum(p[1] for p in cluster) / len(cluster)
        lon = sum(p[2] for p in cluster) / len(cluster)
        hop = distance_m(lat, lon, *clusters[index + 1][0][1:]) if following is not None else 0.0
        # A stay needs fixes spread over STAY_MIN_MS; one fix while passing through is not a stay.
        result.append(
            {
                "start": cluster[0][0],
                "end": max(end, last),
                "lat": lat,
                "lon": lon,
                "stay": last - cluster[0][0] >= STAY_MIN_MS,
                "hop_m": hop,
                "hop_at": following,
            }
        )
    return result


def rebuild_places(db: sqlite3.Connection, names: list[dict]) -> None:
    places = [
        {
            "name": p["name"],
            "lat": float(p["lat"]),
            "lon": float(p["lon"]),
            "radius": float(p.get("radius_m") or STAY_RADIUS_M),
            "minutes": 0.0,
            "named": 1,
        }
        for p in names
    ]
    for stay in sorted((s for s in segments(fixes(db)) if s["stay"]), key=lambda s: s["start"] - s["end"]):
        target = nearest(places, stay["lat"], stay["lon"])
        if target is None:
            target = {
                "name": "",
                "lat": stay["lat"],
                "lon": stay["lon"],
                "radius": PLACE_MERGE_M,
                "minutes": 0.0,
                "named": 0,
            }
            places.append(target)
        target["minutes"] += (stay["end"] - stay["start"]) / 60_000
    unnamed = sorted(
        (p for p in places if not p["named"] and p["minutes"] >= PLACE_MIN_MINUTES),
        key=lambda p: -p["minutes"],
    )
    for rank, place in enumerate(unnamed, 1):
        place["name"] = f"常去地点{rank}"
    db.execute("DELETE FROM places")
    db.executemany(
        "INSERT INTO places(name, lat, lon, radius_m, minutes, named) VALUES(?,?,?,?,?,?)",
        [
            (p["name"], p["lat"], p["lon"], p["radius"], round(p["minutes"]), p["named"])
            for p in places
            if p["named"] or p in unnamed
        ],
    )


def nearest(places: list[dict], lat: float, lon: float) -> dict | None:
    best = None
    for place in places:
        gap = distance_m(place["lat"], place["lon"], lat, lon)
        if gap <= place["radius"] and (best is None or gap < best[0]):
            best = (gap, place)
    return best[1] if best else None


# ---- query side (MCP) ----


def local(t: int) -> datetime:
    return datetime.fromtimestamp(t / 1000, LOCAL_TZ)


def ms(value: datetime) -> int:
    return int(value.timestamp() * 1000)


def amount(text: str) -> str | None:
    match = AMOUNT_RE.search(text)
    return "¥" + next(g for g in match.groups() if g).replace(",", "") if match else None


def coverage(db: sqlite3.Connection, now_ms: int) -> dict:
    first, last = db.execute("SELECT MIN(t), MAX(t) FROM minutes").fetchone()
    cover = {
        "from": local(first).isoformat(timespec="seconds") if first else None,
        "to": local(last).isoformat(timespec="seconds") if last else None,
        "collected_at": (db.execute("SELECT value FROM meta WHERE key='collected_at'").fetchone() or [None])[
            0
        ],
        "basis": "motion",
    }
    if last and now_ms - last > STALE_MS:
        cover["warning"] = "stale_motion"
    return cover


def period(args: dict, default: timedelta, now: datetime) -> tuple[datetime, datetime]:
    until = datetime.fromisoformat(normalized_time(v)) if (v := string_arg(args, "until", 64)) else now
    since = (
        datetime.fromisoformat(normalized_time(v))
        if (v := string_arg(args, "since", 64))
        else until - default
    )
    if since >= until:
        raise ValueError("since must be earlier than until")
    return since, until


def bucket_starts(since: datetime, until: datetime, days: bool) -> list[datetime]:
    start = since.replace(minute=0, second=0, microsecond=0)
    if days:
        start = start.replace(hour=0)
    step = timedelta(days=1) if days else timedelta(hours=1)
    starts = []
    while start < until:
        starts.append(start)
        start = (start + step).astimezone(LOCAL_TZ)
    return starts


def summarize(
    db: sqlite3.Connection, since: datetime, until: datetime, days: bool, now_ms: int
) -> list[dict]:
    starts = bucket_starts(since, until, days)
    bounds = [ms(s) for s in starts] + [
        ms((starts[-1] + (timedelta(days=1) if days else timedelta(hours=1))).astimezone(LOCAL_TZ))
    ]
    lo, hi = ms(since), min(ms(until), now_ms)
    if hi <= lo:
        return []
    buckets = [
        {
            "start": s,
            "minutes": set(),
            "steps": 0,
            "unlocks": 0,
            "screen_ms": 0,
            "visits": [],
            "moved_m": 0.0,
            "notices": [],
            "speech": 0,
            "notes": [],
        }
        for s in starts
    ]

    def index(t: int) -> int | None:
        if not lo <= t < hi:
            return None
        low, high = 0, len(starts) - 1
        while low < high:
            middle = (low + high + 1) // 2
            low, high = (middle, high) if bounds[middle] <= t else (low, middle - 1)
        return low

    def spread(begin: int, end: int, add) -> None:
        begin, end = max(begin, lo), min(end, hi)
        for i in range(len(starts)):
            overlap = min(end, bounds[i + 1]) - max(begin, bounds[i])
            if overlap > 0:
                add(buckets[i], overlap, max(begin, bounds[i]), min(end, bounds[i + 1]))

    # Count only closed, observed foreground intervals. Clip at the local hour/day
    # boundary. A new resume replaces the previous foreground in split-screen.
    cap = 3 * 3600_000
    current = None
    for t, app, state in db.execute(
        "SELECT t,app,state FROM apps WHERE t>=? AND t<? ORDER BY t,rowid", (lo - cap, hi + cap)
    ):
        if current and (state != "pause" or current[1] == app):
            start, name = current
            if 0 < t - start <= cap:

                def add_app(b, n, *_):
                    totals = b.setdefault("app_ms", {})
                    totals[name] = totals.get(name, 0) + n

                spread(start, t, add_app)
            current = None
        if state == "resume":
            current = (t, app)
            if (i := index(t)) is not None:
                buckets[i]["app_resumes"] = buckets[i].get("app_resumes", 0) + 1
    for t, pct, charging in db.execute(
        "SELECT t,percent,charging FROM battery WHERE t>=? AND t<? ORDER BY t,rowid", (lo, hi)
    ):
        b = buckets[index(t)]
        b.setdefault("battery_first", pct)
        b["battery_last"] = pct
        if charging is not None:
            b["charging_last"] = bool(charging)
    for t, transport, vpn in db.execute(
        "SELECT t,transport,vpn FROM network WHERE t>=? AND t<? ORDER BY t,rowid", (lo, hi)
    ):
        b = buckets[index(t)]
        b["network_last"] = transport
        if vpn is not None:
            b["vpn_last"] = bool(vpn)
    for (t,) in db.execute("SELECT t FROM display WHERE state='unlock' AND t>=? AND t<?", (lo, hi)):
        b = buckets[index(t)]
        b["device_unlocks"] = b.get("device_unlocks", 0) + 1

    for (t,) in db.execute("SELECT t FROM minutes WHERE t>=? AND t<?", (lo, hi)):
        buckets[index(t)]["minutes"].add(t // 60_000)
    previous = db.execute("SELECT total FROM steps WHERE t<? ORDER BY t DESC LIMIT 1", (lo,)).fetchone()
    before = previous[0] if previous else None
    for t, total in db.execute("SELECT t, total FROM steps WHERE t>=? AND t<? ORDER BY t", (lo, hi)):
        if before is not None:
            buckets[index(t)]["steps"] += (
                total - before if total >= before else total
            )  # counter resets on reboot
        before = total
    state = db.execute("SELECT state, t FROM screen WHERE t<? ORDER BY t DESC LIMIT 1", (lo,)).fetchone()
    on_since = state[1] if state and state[0] == "on" else None
    for t, value in db.execute("SELECT t, state FROM screen WHERE t>=? AND t<? ORDER BY t", (lo, hi)):
        if value == "on":
            buckets[index(t)]["unlocks"] += 1
            if on_since is None:
                on_since = t
        elif on_since is not None:
            spread(
                on_since,
                min(t, on_since + SCREEN_ON_CAP_MS),
                lambda b, n, *_: b.__setitem__("screen_ms", b["screen_ms"] + n),
            )
            on_since = None
    if on_since is not None:
        spread(
            on_since,
            min(hi, on_since + SCREEN_ON_CAP_MS),
            lambda b, n, *_: b.__setitem__("screen_ms", b["screen_ms"] + n),
        )

    places = [
        {"name": n, "lat": a, "lon": o, "radius": r}
        for n, a, o, r in db.execute("SELECT name, lat, lon, radius_m FROM places")
    ]
    for segment in segments(fixes(db, lo, hi)):
        if segment["hop_at"] is not None and (i := index(segment["hop_at"])) is not None:
            buckets[i]["moved_m"] += segment["hop_m"]
        if not segment["stay"]:
            continue
        place = nearest(places, segment["lat"], segment["lon"])
        label = place["name"] if place else f"{segment['lat']:.4f},{segment['lon']:.4f}"

        def add(bucket, overlap, begin, end, label=label):
            visits = bucket["visits"]
            if visits and visits[-1]["place"] == label and begin - visits[-1]["to"] <= FIX_GAP_MS:
                visits[-1].update(to=end, ms=visits[-1]["ms"] + overlap)  # same place again after a short hop
            else:
                visits.append({"place": label, "from": begin, "to": end, "ms": overlap})

        spread(segment["start"], segment["end"], add)

    for t, app, title, text in db.execute(
        "SELECT t, app, title, text FROM notices WHERE t>=? AND t<? ORDER BY t", (lo, hi)
    ):
        body = " ".join(part for part in ((title if title != app else ""), text) if part)
        item = {"at": local(t).isoformat(timespec="seconds"), "app": app, "text": body[:300]}
        if value := amount(body):
            item["amount"] = value
        buckets[index(t)]["notices"].append(item)
    for (t,) in db.execute("SELECT t FROM speech WHERE t>=? AND t<?", (lo, hi)):
        buckets[index(t)]["speech"] += 1
    for t, kind, detail in db.execute(
        "SELECT t, kind, detail FROM notes WHERE t>=? AND t<? ORDER BY t", (lo, hi)
    ):
        notes = buckets[index(t)]["notes"]
        repeat = next(
            (n for n in notes if n["kind"] == kind == "microphone" and n.get("detail") == detail), None
        )
        if repeat:  # the app logs a busy microphone every few minutes
            repeat["count"] = repeat.get("count", 1) + 1
        else:
            notes.append(
                {
                    "at": local(t).isoformat(timespec="seconds"),
                    "kind": kind,
                    **({"detail": detail} if detail else {}),
                }
            )

    items = []
    for bucket in buckets:
        if not (
            bucket["minutes"]
            or bucket["visits"]
            or bucket["notices"]
            or bucket["speech"]
            or bucket["notes"]
            or "battery_first" in bucket
            or "network_last" in bucket
            or "device_unlocks" in bucket
            or "app_ms" in bucket
            or "app_resumes" in bucket
            or bucket["steps"]
            or bucket["unlocks"]
            or bucket["screen_ms"]
            or bucket["moved_m"]
        ):
            continue
        if days:  # a day lists total time per place, longest first
            totals: dict[str, dict] = {}
            for visit in bucket["visits"]:
                totals.setdefault(visit["place"], {"place": visit["place"], "ms": 0})["ms"] += visit["ms"]
            stays = sorted(totals.values(), key=lambda p: -p["ms"])
        else:
            stays = bucket["visits"]
        item = {
            "start": bucket["start"].isoformat(timespec="seconds"),
            "recorded_minutes": len(bucket["minutes"]),
            "steps": bucket["steps"],
            "screen_unlocks": bucket["unlocks"],
            "screen_minutes": round(bucket["screen_ms"] / 60_000),
            "places": [
                {
                    "place": p["place"],
                    "minutes": round(p["ms"] / 60_000),
                    **(
                        {}
                        if days
                        else {
                            "from": local(p["from"]).strftime("%H:%M"),
                            "to": local(p["to"]).strftime("%H:%M"),
                        }
                    ),
                }
                for p in stays[:10]
                if p["ms"] >= 60_000
            ],
            "moved_km": round(bucket["moved_m"] / 1000, 1),
            "speech_lines": bucket["speech"],
        }
        item.update(
            {
                k: bucket[k]
                for k in (
                    "app_resumes",
                    "battery_first",
                    "battery_last",
                    "charging_last",
                    "network_last",
                    "vpn_last",
                    "device_unlocks",
                )
                if k in bucket
            }
        )
        if "app_ms" in bucket:
            item["top_apps"] = [
                {"app": name, "seconds": round(value / 1000, 1)}
                for name, value in sorted(bucket["app_ms"].items(), key=lambda pair: -pair[1])[:8]
            ]
        if bucket["notices"]:
            item["payment_notices"] = bucket["notices"][:30]
            item["notice_count"] = len(bucket["notices"])
            if len(bucket["notices"]) > 30:
                item["notices_truncated"] = True
        if bucket["notes"]:
            item["notes"] = bucket["notes"][:20]
            item["mark_count"] = sum(n["kind"] == "mark" for n in bucket["notes"])
            if len(bucket["notes"]) > 20:
                item["notes_truncated"] = True
        items.append(item)
    return items


def hourly(db, source, start, end, now):
    """A timeline keeps counts and device state, never locations or speech text."""
    fields = (
        "recorded_minutes", "steps", "screen_minutes", "speech_lines", "notice_count",
        "device_unlocks", "battery_first", "battery_last", "charging_last",
        "network_last", "vpn_last", "app_resumes",
    )
    counts = {}
    for row in summarize(db, start, end, False, ms(now)):
        brief = {k: row[k] for k in fields if k in row}
        if row.get("top_apps"):
            brief["top_apps"] = row["top_apps"][:3]
        if row.get("mark_count"):
            brief["marks"] = row["mark_count"]
        counts[int(row["start"][11:13])] = {source.name: brief}
    info = coverage(db, ms(now))
    return counts, {
        "newest": info["to"],
        "collected_at": info["collected_at"],
        **({"warning": info["warning"]} if info.get("warning") else {}),
    }


def merge_page(combined, page):
    """Only summaries carry an effective time window and a dictionary of places."""
    if "window" in page:
        combined["window"]["until"] = page["window"]["until"]
        known = {p["place"] for p in combined["places"]}
        combined["places"].extend(p for p in page["places"] if p["place"] not in known)


def event_cursor(scope, t, rowid):
    # The clock and row identifier remain exact, even for simultaneous events.
    tag = bytes.fromhex(scope_hash(scope, [t, rowid]))
    return f"~{t}.{rowid}." + base64.urlsafe_b64encode(tag).decode("ascii")


def event_position(args, scope):
    token = string_arg(args, "cursor", 4096)
    if not token or not token.startswith("~"):
        return decode_cursor(args, scope, (int, int))
    match = re.fullmatch(r"~(-?[0-9]{1,19})\.([0-9]{1,19})\.[a-zA-Z0-9_-]{16}", token)
    if match:
        t, rowid = map(int, match.groups())
        if -(2**63) <= t < 2**63 and 0 < rowid < 2**63 and event_cursor(scope, t, rowid) == token:
            return [t, rowid]
    raise ValueError("Invalid phone cursor. Keep view, filters and order unchanged.")


def search_liferecord(
    connection: sqlite3.Connection, args: dict, now: datetime | None = None
) -> dict[str, Any]:
    now = (now or datetime.now(LOCAL_TZ)).astimezone(LOCAL_TZ)
    keyword = string_arg(args, "keyword", 200)
    view = string_arg(args, "view", 16) or ("speech" if keyword else "hours")
    if view not in ("hours", "days", "speech", "notices", *DEVICE_VIEWS):
        raise ValueError("view must be hours, days, speech, notices, apps, battery, network or display")
    if keyword and view not in ("speech", "notices", "apps"):
        raise ValueError("keyword applies to speech, notices or apps only")
    cover = coverage(connection, ms(now))
    since_text, until_text = (
        normalized_time(v) if (v := string_arg(args, k, 64)) else None for k in ("since", "until")
    )
    if since_text and until_text and datetime.fromisoformat(since_text) >= datetime.fromisoformat(until_text):
        raise ValueError("since must be earlier than until")
    if view in ("hours", "days"):
        days = view == "days"
        step = timedelta(days=1) if days else timedelta(hours=1)
        limit = int_arg(args, "limit", 7 if days else 24, 1, 62 if days else 72)
        # An omitted until means "now on page one". Never hash a moving clock.
        scope = scope_hash("search_liferecord", {"view": view, "since": since_text, "until": until_text})
        cursor = decode_cursor(args, scope, (str,) if until_text else (str, str))
        if cursor and not all(cursor):
            raise ValueError("Invalid time cursor. Restart without cursor.")
        anchor = datetime.fromisoformat(normalized_time(cursor[1])) if cursor and not until_text else now
        since, until = period(args, timedelta(days=7) if days else timedelta(hours=24), anchor)
        if cursor:
            resume = datetime.fromisoformat(normalized_time(cursor[0]))
            if not since < resume < until:
                raise ValueError("Invalid time cursor. Restart without cursor.")
            since = resume
        first = since.replace(minute=0, second=0, microsecond=0)
        if days:
            first = first.replace(hour=0)
        window_end = min(until, first + step * limit)
        items = summarize(connection, since, window_end, days, ms(now))
        more = window_end < until
        key = [window_end.isoformat()] + ([] if until_text else [until.isoformat()])
        return {
            "view": view,
            "items": items,
            "coverage": cover,
            "places": known_places(connection, items),
            "window": {"since": since.isoformat(), "until": window_end.isoformat()},
            "page": {
                "returned": len(items),
                "has_more": more,
                "next_cursor": encode_cursor(scope, key) if more else None,
            },
        }

    order = string_arg(args, "order", 8) or "desc"
    if order not in ("asc", "desc"):
        raise ValueError("order must be asc or desc")
    limit = int_arg(args, "limit", 50, 1, MAX_LIMIT)
    scope = scope_hash(
        "search_liferecord",
        {"view": view, "keyword": keyword, "since": since_text, "until": until_text, "order": order},
    )
    cursor = event_position(args, scope)
    clauses, params = [], []
    if keyword:
        words = [w.strip() for w in keyword.split("|") if w.strip()]
        if not 1 <= len(words) <= 12:
            raise ValueError("Use 1 to 12 nonempty keywords separated by |")
        columns = (
            ("app", "title", "text") if view == "notices" else (("app",) if view == "apps" else ("text",))
        )
        clauses.append("(" + " OR ".join(f"{c} LIKE ? ESCAPE '\\'" for _ in words for c in columns) + ")")
        params += [like(w) for w in words for _ in columns]
    for value, op in ((since_text, ">="), (until_text, "<")):
        if value:
            clauses.append(f"t {op} ?")
            params.append(ms(datetime.fromisoformat(value)))
    if cursor:
        clauses.append(f"(t, rowid) {'<' if order == 'desc' else '>'} (?, ?)")
        params += cursor
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    fields = "text, app, title" if view == "notices" else "text"
    if view == "speech":
        last = connection.execute("SELECT MAX(t) FROM speech").fetchone()[0]
        cover["speech_latest"] = local(last).isoformat(timespec="seconds") if last is not None else None
    if view in DEVICE_VIEWS:
        fields = ", ".join(DEVICE_VIEWS[view])
        first, last, n = connection.execute(f"SELECT MIN(t),MAX(t),COUNT(*) FROM {view}").fetchone()
        cover = {
            "rows": n,
            "from": local(first).isoformat() if first is not None else None,
            "to": local(last).isoformat() if last is not None else None,
            "collected_at": cover.get("collected_at"),
        }
    rows = connection.execute(
        f"SELECT rowid, t, {fields} FROM {view}{where} ORDER BY t {order}, rowid {order} LIMIT ?",
        params + [limit + 1],
    ).fetchall()
    more = len(rows) > limit
    rows = rows[:limit]
    items = []
    for _, t, text, *notice in rows:
        item = {
            "at": local(t).isoformat(timespec="milliseconds" if t % 1000 else "seconds"),
            "text": text or "",
        }
        if view in DEVICE_VIEWS:
            item.pop("text")
            for field, value in zip(DEVICE_VIEWS[view], (text, *notice)):
                item[field] = (
                    bool(value)
                    if value is not None and field in ("charging", "vpn", "metered", "validated")
                    else value
                )
        elif notice:
            app, title = notice
            item.update(app=app, title=title, amount=amount(f"{title or ''} {text or ''}"))
        items.append(item)
    return {
        "view": view,
        "items": items,
        "coverage": cover,
        "page": {
            "returned": len(rows),
            "has_more": more,
            "next_cursor": event_cursor(scope, rows[-1][1], rows[-1][0]) if more else None,
        },
    }


def known_places(connection: sqlite3.Connection, items: list[dict]) -> list[dict]:
    used = {p["place"] for item in items for p in item["places"]}
    places: dict[str, dict] = {}
    # One name can cover several points (GPS drift around the same building): report the main one.
    for name, lat, lon, minutes, named in connection.execute(
        "SELECT name, lat, lon, minutes, named FROM places ORDER BY minutes DESC"
    ):
        if name in used and name not in places:
            places[name] = {
                "place": name,
                "lat": round(lat, 5),
                "lon": round(lon, 5),
                "total_hours": 0.0,
                "named_by_owner": bool(named),
            }
        if name in places:
            places[name]["total_hours"] = round(places[name]["total_hours"] + minutes / 60, 1)
    return list(places.values())


def tool_definition(string: dict, dates: dict) -> tuple:
    return (
        "search_liferecord",
        "查询手机生活记录",
        "Owner's phone log (LifeRecord app): where they were, steps, screen use, payment notifications, "
        "ambient speech transcripts. view=hours (default, last 24 h) or days (last 7 days) summarizes a period, oldest first. "
        "view=speech searches transcripts; notices searches payment notifications (may duplicate purchases). "
        "apps lists resume/pause/reset, battery, network and display list device events. Keyword is literal (| = any). "
        "Transcripts are automatic and may be wrong or other people's words.",
        {
            "view": {"type": "string", "enum": ["hours", "days", "speech", "notices", *DEVICE_VIEWS]},
            "keyword": {
                **string,
                "maxLength": 200,
                "description": "speech (default with keyword), notices or apps: literal substring; | = any.",
            },
            **dates,
            "order": {"type": "string", "enum": ["desc", "asc"], "description": "For event views only."},
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": MAX_LIMIT,
                "description": "Buckets (hours max 72, days max 62) or speech lines.",
            },
            "cursor": {"type": "string", "maxLength": 4096},
        },
        [],
        {
            "type": "object",
            "properties": {
                "items": {"type": "array"},
                "coverage": {"type": "object"},
                "page": {"type": "object"},
            },
            "required": ["items", "coverage", "page"],
        },
    )
