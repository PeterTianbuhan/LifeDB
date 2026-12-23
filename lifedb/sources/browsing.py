from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Any

from ..mcp_common import (
    decode_cursor,
    encode_cursor,
    int_arg,
    like,
    normalized_time,
    scope_hash,
    string_arg,
)

MAX_LIMIT = 100


def ensure_schema(connection: sqlite3.Connection) -> None:
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS visits(
          profile TEXT NOT NULL, visit_id INTEGER NOT NULL,
          visited_at TEXT NOT NULL, url TEXT NOT NULL, title TEXT, host TEXT,
          device TEXT NOT NULL, transition TEXT, duration_seconds INTEGER,
          search_term TEXT,
          PRIMARY KEY(profile, visit_id));
        CREATE INDEX IF NOT EXISTS visits_time ON visits(visited_at);
        CREATE INDEX IF NOT EXISTS visits_host_time ON visits(host, visited_at);
        CREATE TABLE IF NOT EXISTS devices(guid TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT);
        CREATE TABLE IF NOT EXISTS collections(profile TEXT PRIMARY KEY, collected_at TEXT NOT NULL,
          last_visit_id INTEGER NOT NULL, earliest_in_source TEXT);
    """)


def device_names(connection: sqlite3.Connection) -> dict[str, str]:
    names = {
        guid: f"{name} ({kind})" if kind else name
        for guid, name, kind in connection.execute("SELECT guid, name, kind FROM devices")
    }
    names["local"] = "this PC"
    return names


def search_browsing(connection: sqlite3.Connection, args: dict, *, origin="local_index") -> dict[str, Any]:
    keyword = string_arg(args, "keyword", 200)
    host = string_arg(args, "host", 200)
    device = string_arg(args, "device", 80)
    searches_only = args.get("searches_only", False)
    if type(searches_only) is not bool:
        raise ValueError("searches_only must be a boolean")
    since, until = (
        normalized_time(v) if (v := string_arg(args, k, 64)) else None for k in ("since", "until")
    )
    order = string_arg(args, "order", 8) or "desc"
    if order not in ("asc", "desc"):
        raise ValueError("order must be asc or desc")
    limit = int_arg(args, "limit", 30, 1, MAX_LIMIT)
    filters = {
        "keyword": keyword,
        "host": host,
        "device": device,
        "searches": searches_only,
        "since": since,
        "until": until,
        "order": order,
    }
    scope = scope_hash("search_browsing", filters)
    cursor = decode_cursor(args, scope, (str, str, int))

    names = device_names(connection)
    clauses, params = [], []
    if keyword:
        words = [w.strip() for w in keyword.split("|") if w.strip()][:12]
        if not words:
            raise ValueError("keyword is empty")
        clauses.append(
            "("
            + " OR ".join(
                "(title LIKE ? ESCAPE '\\' OR url LIKE ? ESCAPE '\\' OR search_term LIKE ? ESCAPE '\\')"
                for _ in words
            )
            + ")"
        )
        params.extend(like(w) for w in words for _ in range(3))
    if host:
        clauses.append("(host=? OR host LIKE ? ESCAPE '\\')")
        params.extend([host.lower(), "%." + host.lower().replace("_", "\\_")])
    if device:
        guids = [g for g, n in names.items() if device.casefold() in n.casefold()]
        clauses.append(f"device IN ({','.join('?' for _ in guids)})" if guids else "0")
        params.extend(guids)
    if searches_only:
        clauses.append("search_term IS NOT NULL")
    for value, op in ((since, ">="), (until, "<")):
        if value:
            clauses.append(f"visited_at {op} ?")
            params.append(value)
    if cursor:
        op = "<" if order == "desc" else ">"
        clauses.append(f"(visited_at,profile,visit_id) {op} (?,?,?)")
        params.extend(cursor)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = connection.execute(
        f"SELECT profile,visit_id,visited_at,url,title,host,device,transition,duration_seconds,search_term FROM visits{where} "
        f"ORDER BY visited_at {order},profile {order},visit_id {order} LIMIT ?",
        params + [limit + 1],
    ).fetchall()
    more = len(rows) > limit
    rows = rows[:limit]
    items = []
    for profile, vid, at, url, title, host_, dev, transition, duration, term in rows:
        previous = items[-1] if items else None
        # Redirects and reloads log the same page several times within seconds.
        if (
            previous
            and previous["url"] == url
            and previous["device"] == names.get(dev, dev)
            and abs(
                datetime.fromisoformat(previous["visited_at"]).timestamp()
                - datetime.fromisoformat(at).timestamp()
            )
            < 60
        ):
            continue
        item = {"visited_at": at, "title": title, "url": url, "device": names.get(dev, dev)}
        if term:
            item["search_term"] = term
        if duration:
            item["seconds_on_page"] = duration
        if transition == "typed":
            item["typed"] = True
        items.append(item)
    span = connection.execute("SELECT MIN(visited_at), MAX(visited_at), COUNT(*) FROM visits").fetchone()
    collected = connection.execute("SELECT MAX(collected_at) FROM collections").fetchone()[0]
    return {
        "items": items,
        "coverage": {
            "from": span[0],
            "to": span[1],
            "visits": span[2],
            "collected_at": collected,
            "source": origin,
        },
        "page": {
            "returned": len(items),
            "has_more": more,
            "next_cursor": encode_cursor(scope, [rows[-1][2], rows[-1][0], rows[-1][1]]) if more else None,
        },
    }


def tool_definition(string: dict, dates: dict) -> tuple:
    return (
        "search_browsing",
        "查询浏览记录",
        "Owner's Chrome history: from the provided history index. Newest first. "
        "keyword matches title/URL/search terms literally (| = any). host limits to a site (github.com includes subdomains). "
        "searches_only=true lists what was searched. Use it to see what the owner was reading or looking up at a time.",
        {
            "keyword": {**string, "description": "Literal substring of title, URL or search term; | = any."},
            "host": {**string, "description": "Site, e.g. github.com (subdomains included)."},
            "device": {**string, "description": "Partial device name, e.g. MacBook, ANDROID, this PC."},
            "searches_only": {"type": "boolean"},
            **dates,
            "order": {"type": "string", "enum": ["desc", "asc"]},
            "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIMIT},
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
