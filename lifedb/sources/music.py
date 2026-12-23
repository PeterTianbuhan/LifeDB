from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta

from ..mcp_common import (
    decode_cursor,
    encode_cursor,
    int_arg,
    like,
    normalized_time,
    scope_hash,
    string_arg,
)


def ensure_schema(db: sqlite3.Connection) -> None:
    db.executescript("""
        CREATE TABLE IF NOT EXISTS songs(song_id TEXT PRIMARY KEY, name TEXT, artists TEXT, album TEXT, duration_seconds INTEGER);
        CREATE TABLE IF NOT EXISTS plays(song_id TEXT NOT NULL, played_at TEXT NOT NULL, device TEXT, source TEXT NOT NULL,
          listened_seconds INTEGER, PRIMARY KEY(song_id, played_at));
        CREATE INDEX IF NOT EXISTS plays_time ON plays(played_at);
        CREATE TABLE IF NOT EXISTS rankings(taken_on TEXT NOT NULL, period TEXT NOT NULL, rank INTEGER NOT NULL,
          song_id TEXT NOT NULL, play_count INTEGER, PRIMARY KEY(taken_on, period, song_id));
        CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
    """)


MAX_LIMIT = 100
VIEWS = ("plays", "top", "rankings", "estimated")
DEVICES = {"android": "手机", "iphone": "手机", "pc": "电脑", "mac": "电脑"}
PLAY_COLUMNS = ("s.name", "s.artists", "s.album")
SONG_COLUMNS = ("s.name", "s.artists")


def keyword_clause(keyword: str | None, columns: tuple[str, ...]) -> tuple[list[str], list]:
    if not keyword:
        return [], []
    words = [word.strip() for word in keyword.split("|") if word.strip()][:12]
    if not words:
        raise ValueError("keyword is empty")
    one = "(" + " OR ".join(f"{column} LIKE ? ESCAPE '\\'" for column in columns) + ")"
    return ["(" + " OR ".join(one for _ in words) + ")"], [like(word) for word in words for _ in columns]


def calendar_day(value: str | None) -> str | None:
    """Shanghai calendar day of a normalized since/until, for daily snapshot rows."""
    return datetime.fromisoformat(value).date().isoformat() if value else None


def play_coverage(connection: sqlite3.Connection) -> dict:
    span = connection.execute("SELECT MIN(played_at), MAX(played_at), COUNT(*) FROM plays").fetchone()
    return {"from": span[0], "to": span[1], "plays": span[2]}


def _as_count(value):
    return value if type(value) is int else None


def _per_day(plays: int, span: int) -> int | float:
    return plays // span if plays % span == 0 else round(plays / span, 2)


def _display(row: dict) -> tuple[str, str | None, str]:
    song_id = str(row["song_id"])
    return row.get("song") or f"song {song_id}", row.get("artists"), song_id


def _estimate_row(
    *,
    status,
    attribution,
    song,
    artists,
    song_id,
    compared_to,
    from_date,
    to_date,
    span_days,
    before,
    after,
    estimated,
    per_day,
    raw,
    absent,
    note,
) -> dict:
    return {
        "estimate": True,
        "status": status,
        "attribution": attribution,
        "compared_to": compared_to,
        "from_date": from_date,
        "to_date": to_date,
        "span_days": span_days,
        "song": song,
        "artists": artists,
        "song_id": song_id,
        "all_time_before": before,
        "all_time_after": after,
        "estimated_plays": estimated,
        "estimated_per_day": per_day,
        "raw_delta": raw,
        "absent_snapshots": absent,
        "note": note,
    }


def _baseline(row: dict, *, reappeared: bool) -> dict:
    song, artists, song_id = _display(row)
    count = _as_count(row.get("play_count"))
    day = row["taken_on"]
    shown = count if count is not None else "missing"
    if reappeared:
        note = (
            f"Back on the all-time top list on {day}. {shown} is the official cumulative play_count "
            "and is not differenced against the earlier snapshot, because the song was off the list in between."
        )
        attribution = "reappeared"
    else:
        note = f"First all-time snapshot for this song. {shown} is the official cumulative play_count, not plays on {day}."
        attribution = "baseline"
    return _estimate_row(
        status="baseline",
        attribution=attribution,
        song=song,
        artists=artists,
        song_id=song_id,
        compared_to=None,
        from_date=day,
        to_date=day,
        span_days=None,
        before=None,
        after=count,
        estimated=None,
        per_day=None,
        raw=None,
        absent=None,
        note=note,
    )


def _unknown(prev: dict, absent: list[str]) -> dict:
    song, artists, song_id = _display(prev)
    start, end = absent[0], absent[-1]
    span = (date.fromisoformat(end) - date.fromisoformat(start)).days + 1
    when = start if start == end else f"{start} through {end}"
    unit = "snapshot day" if len(absent) == 1 else "snapshot days"
    return _estimate_row(
        status="unknown",
        attribution="left_top_list",
        song=song,
        artists=artists,
        song_id=song_id,
        compared_to=prev["taken_on"],
        from_date=start,
        to_date=end,
        span_days=span,
        before=_as_count(prev.get("play_count")),
        after=None,
        estimated=None,
        per_day=None,
        raw=None,
        absent=len(absent),
        note=f"Off the official all-time top list on {len(absent)} {unit} ({when}). Plays are unknown, not zero.",
    )


def _difference(prev: dict, row: dict) -> dict:
    song, artists, song_id = _display(row)
    start, end = date.fromisoformat(prev["taken_on"]), date.fromisoformat(row["taken_on"])
    span = (end - start).days
    from_date = (start + timedelta(days=1)).isoformat()
    before, after = _as_count(prev.get("play_count")), _as_count(row.get("play_count"))
    common = dict(
        song=song,
        artists=artists,
        song_id=song_id,
        compared_to=prev["taken_on"],
        from_date=from_date,
        to_date=row["taken_on"],
        span_days=span,
        before=before,
        after=after,
        absent=None,
    )
    if before is None or after is None:
        return _estimate_row(
            status="unknown",
            attribution="missing_play_count",
            estimated=None,
            per_day=None,
            raw=None,
            note="Official all-time play_count is missing on one of these snapshots, so the difference is unknown, not zero.",
            **common,
        )
    raw = after - before
    if raw < 0:
        note = f"Official all-time play_count fell from {before} to {after}; clamped to 0."
        if span != 1:
            note += f" Snapshots jump from {prev['taken_on']} to {row['taken_on']} ({span} days)."
        return _estimate_row(
            status="estimate",
            attribution="clamped_reset",
            estimated=0,
            per_day=0,
            raw=raw,
            note=note,
            **common,
        )
    per_day = _per_day(raw, span)
    if span == 1:
        attribution = "snapshot_day"
        note = "Difference of the official all-time play_count since the previous day's snapshot."
    else:
        attribution = "spread_across_gap"
        note = (
            f"No ranking snapshot between {prev['taken_on']} and {row['taken_on']}. "
            f"{raw} is the total change in official all-time play_count over {span} days, spread evenly ({per_day} per day)."
        )
    return _estimate_row(
        status="estimate",
        attribution=attribution,
        estimated=raw,
        per_day=per_day,
        raw=raw,
        note=note,
        **common,
    )


def estimate_daily_plays(observations: list[dict], snapshot_dates: list[str]) -> list[dict]:
    """Daily-play estimates from official all-time ``play_count`` snapshots.

    ``observations`` are the days a song appeared: ``taken_on``, ``song_id``, ``song``, ``artists``, ``play_count``.
    ``snapshot_dates`` is every day an all-time chart was stored, including days a song was absent.
    A date in ``snapshot_dates`` with no row for a song means it had left the top list (unknown, not zero).
    A gap in ``snapshot_dates`` itself means collection missed those days; the difference is spread across them.
    """
    dates = sorted(
        {day for day in snapshot_dates if day}
        | {row["taken_on"] for row in observations if row.get("taken_on")}
    )
    by_song: dict[str, dict[str, dict]] = {}
    for row in observations:
        by_song.setdefault(str(row["song_id"]), {})[row["taken_on"]] = row
    results = []
    for song_id in sorted(by_song):
        series = [by_song[song_id][day] for day in sorted(by_song[song_id])]
        previous = None
        for row in series:
            if previous is None:
                results.append(_baseline(row, reappeared=False))
            else:
                between = [day for day in dates if previous["taken_on"] < day < row["taken_on"]]
                if between:
                    results.append(_unknown(previous, between))
                    results.append(_baseline(row, reappeared=True))
                else:
                    results.append(_difference(previous, row))
            previous = row
        if previous is not None:
            after = [day for day in dates if day > previous["taken_on"]]
            if after:
                results.append(_unknown(previous, after))
    return results


def _in_estimate_window(row: dict, since: str | None, until: str | None) -> bool:
    # Counts attach to the snapshot that closed them, so a range sums each gap once.
    # An unknown span is a warning: include it when the window overlaps the absence.
    if row["status"] == "unknown":
        if since and row["to_date"] < since:
            return False
        if until and row["from_date"] >= until:
            return False
        return True
    if since and row["to_date"] < since:
        return False
    if until and row["to_date"] >= until:
        return False
    return True


def _rankings_meta(connection: sqlite3.Connection) -> dict:
    span = connection.execute(
        "SELECT MIN(taken_on), MAX(taken_on), COUNT(DISTINCT taken_on) FROM rankings"
    ).fetchone()
    return {"from": span[0], "to": span[1], "days": span[2]}


def search_rankings(
    connection: sqlite3.Connection, args: dict, keyword, since, until, limit, coverage
) -> dict:
    clauses, params = keyword_clause(keyword, SONG_COLUMNS)
    if since:
        clauses.append("r.taken_on >= ?")
        params.append(since)
    if until:
        clauses.append("r.taken_on < ?")
        params.append(until)
    scope = scope_hash(
        "search_music", {"view": "rankings", "keyword": keyword, "since": since, "until": until}
    )
    cursor = decode_cursor(args, scope, (str, str))
    if cursor:
        clauses.append("(r.taken_on < ? OR (r.taken_on = ? AND r.song_id < ?))")
        params.extend((cursor[0], cursor[0], cursor[1]))
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = connection.execute(
        "SELECT r.taken_on, r.song_id, MAX(s.name), MAX(s.artists),"
        " MAX(CASE WHEN r.period='week' THEN r.play_count END),"
        " MAX(CASE WHEN r.period='all' THEN r.play_count END),"
        " MIN(CASE WHEN r.period='week' THEN r.rank END),"
        " MIN(CASE WHEN r.period='all' THEN r.rank END)"
        f" FROM rankings r LEFT JOIN songs s ON s.song_id=r.song_id{where}"
        " GROUP BY r.taken_on, r.song_id ORDER BY r.taken_on DESC, r.song_id DESC LIMIT ?",
        [*params, limit + 1],
    ).fetchall()
    more = len(rows) > limit
    rows = rows[:limit]
    items = [
        {
            "taken_on": taken_on,
            "song": name or f"song {sid}",
            "artists": artists,
            "song_id": sid,
            "week_play_count": week,
            "all_time_play_count": total,
            "week_rank": week_rank,
            "all_time_rank": all_rank,
        }
        for taken_on, sid, name, artists, week, total, week_rank, all_rank in rows
    ]
    return {
        "view": "rankings",
        "items": items,
        "rankings": _rankings_meta(connection),
        "coverage": coverage,
        "page": {
            "returned": len(items),
            "has_more": more,
            "next_cursor": encode_cursor(scope, [rows[-1][0], rows[-1][1]]) if more else None,
        },
    }


def search_estimated(
    connection: sqlite3.Connection, args: dict, keyword, since, until, limit, coverage
) -> dict:
    dates = [
        row[0]
        for row in connection.execute(
            "SELECT DISTINCT taken_on FROM rankings WHERE period='all' ORDER BY taken_on"
        )
    ]
    clauses, params = ["r.period='all'"], []
    text, text_params = keyword_clause(keyword, SONG_COLUMNS)
    clauses.extend(text)
    params.extend(text_params)
    observed = connection.execute(
        "SELECT r.taken_on, r.song_id, s.name, s.artists, r.play_count"
        " FROM rankings r LEFT JOIN songs s ON s.song_id=r.song_id WHERE "
        + " AND ".join(clauses)
        + " ORDER BY r.song_id, r.taken_on",
        params,
    ).fetchall()
    rows = estimate_daily_plays(
        [
            {"taken_on": taken_on, "song_id": sid, "song": name, "artists": artists, "play_count": count}
            for taken_on, sid, name, artists, count in observed
        ],
        dates,
    )
    rows = [row for row in rows if _in_estimate_window(row, since, until)]
    rows.sort(
        key=lambda row: (row["to_date"], row["song_id"], row["from_date"] or "", row["attribution"]),
        reverse=True,
    )
    scope = scope_hash(
        "search_music", {"view": "estimated", "keyword": keyword, "since": since, "until": until}
    )
    cursor = decode_cursor(args, scope, (str, str, str, str))
    if cursor:
        key = tuple(cursor)
        rows = [
            row
            for row in rows
            if (row["to_date"], row["song_id"], row["from_date"] or "", row["attribution"]) < key
        ]
    more = len(rows) > limit
    page = [{k: v for k, v in row.items() if k != "note"} for row in rows[:limit]]
    section = {
        "label": "estimate",
        "derived_from": "official_all_time_play_count",
        "separate_from": "per_play_history",
        "snapshots_from": dates[0] if dates else None,
        "snapshots_to": dates[-1] if dates else None,
        "snapshot_days": len(dates),
    }
    cursor_key = (
        [page[-1]["to_date"], page[-1]["song_id"], page[-1]["from_date"] or "", page[-1]["attribution"]]
        if more
        else None
    )
    return {
        "view": "estimated",
        "items": page,
        "estimated_plays": section,
        "coverage": coverage,
        "page": {
            "returned": len(page),
            "has_more": more,
            "next_cursor": encode_cursor(scope, cursor_key) if cursor_key else None,
        },
    }


def search_music(connection: sqlite3.Connection, args: dict) -> dict:
    view = string_arg(args, "view", 16) or "plays"
    if view not in VIEWS:
        raise ValueError("view must be plays, top, rankings or estimated")
    keyword = string_arg(args, "keyword", 200)
    since, until = (
        normalized_time(value) if (value := string_arg(args, key, 64)) else None for key in ("since", "until")
    )
    limit = int_arg(args, "limit", 30, 1, MAX_LIMIT)
    coverage = play_coverage(connection)
    if view in ("rankings", "estimated"):
        day_since, day_until = calendar_day(since), calendar_day(until)
        if view == "rankings":
            return search_rankings(connection, args, keyword, day_since, day_until, limit, coverage)
        return search_estimated(connection, args, keyword, day_since, day_until, limit, coverage)
    clauses, params = keyword_clause(keyword, PLAY_COLUMNS)
    for value, op in ((since, ">="), (until, "<")):
        if value:
            clauses.append(f"p.played_at {op} ?")
            params.append(value)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    scope = scope_hash("search_music", {"view": view, "keyword": keyword, "since": since, "until": until})
    if view == "top":
        rows = connection.execute(
            f"SELECT s.song_id, s.name, s.artists, s.album, COUNT(*) AS n, MAX(p.played_at) FROM plays p "
            f"LEFT JOIN songs s ON s.song_id=p.song_id{where} GROUP BY p.song_id ORDER BY n DESC, MAX(p.played_at) DESC LIMIT ?",
            params + [limit],
        ).fetchall()
        items = [
            {"song": name, "artists": artists, "album": album, "plays": n, "last_played_at": last}
            for _, name, artists, album, n, last in rows
        ]
        all_time = connection.execute(
            "SELECT s.name, s.artists, r.play_count FROM rankings r LEFT JOIN songs s ON s.song_id=r.song_id "
            "WHERE r.period='all' AND r.taken_on=(SELECT MAX(taken_on) FROM rankings WHERE period='all') ORDER BY r.rank LIMIT 10"
        ).fetchall()
        return {
            "view": "top",
            "items": items,
            "coverage": coverage,
            "netease_all_time_top": [{"song": a, "artists": b, "play_count": c} for a, b, c in all_time],
            "page": {"returned": len(items), "has_more": False, "next_cursor": None},
        }
    cursor = decode_cursor(args, scope, (str, str))
    if cursor:
        clauses.append("(p.played_at, p.song_id) < (?, ?)")
        params.extend(cursor)
        where = " WHERE " + " AND ".join(clauses)
    rows = connection.execute(
        f"SELECT p.played_at, p.song_id, s.name, s.artists, s.album, p.device, p.listened_seconds, s.duration_seconds "
        f"FROM plays p LEFT JOIN songs s ON s.song_id=p.song_id{where} ORDER BY p.played_at DESC, p.song_id DESC LIMIT ?",
        params + [limit + 1],
    ).fetchall()
    more = len(rows) > limit
    rows = rows[:limit]
    items = []
    for at, sid, name, artists, album, device, listened, duration in rows:
        item = {"played_at": at, "song": name or f"song {sid}", "artists": artists, "album": album}
        if device:
            item["device"] = DEVICES.get(device, device)
        if listened and duration and listened < duration * 0.5:
            item["skipped_after_seconds"] = listened
        items.append(item)
    return {
        "view": "plays",
        "items": items,
        "coverage": coverage,
        "page": {
            "returned": len(items),
            "has_more": more,
            "next_cursor": encode_cursor(scope, [rows[-1][0], rows[-1][1]]) if more else None,
        },
    }


def _who(item: dict) -> str:
    return f"{item['song']} — {item['artists'] or '未知歌手'}"


def music_text(payload: dict) -> str:
    view = payload["view"]
    if view == "rankings":
        return _rankings_text(payload)
    if view == "estimated":
        return _estimated_text(payload)
    cover = payload["coverage"]
    lines = (
        [f"网易云播放 {(cover['from'] or '')[:10]} 至 {(cover['to'] or '')[:10]}，共 {cover['plays']} 次"]
        if cover["from"]
        else []
    )
    if view == "top":
        for n, item in enumerate(payload["items"], 1):
            lines.append(
                f"#{n} {item['song']} — {item['artists'] or '未知歌手'}：{item['plays']} 次（最近 {item['last_played_at'][:10]}）"
            )
        if payload.get("netease_all_time_top"):
            lines.append(
                "网易云统计的累计最常听："
                + "；".join(f"{x['song']}（{x['play_count']} 次）" for x in payload["netease_all_time_top"])
            )
    else:
        for n, item in enumerate(payload["items"], 1):
            extra = f"，{item['skipped_after_seconds']} 秒后切走" if item.get("skipped_after_seconds") else ""
            where = f" [{item['device']}]" if item.get("device") else ""
            lines.append(
                f"#{n} {item['played_at'][:16].replace('T', ' ')}{where} {item['song']} — {item['artists'] or '未知歌手'}{extra}"
            )
    if not payload["items"]:
        lines.append("没有匹配的播放记录。")
    if payload["page"]["has_more"]:
        lines.append("未完")
    return "\n".join(lines)


def _count(value) -> str:
    return "—" if value is None else str(value)


def _rankings_text(payload: dict) -> str:
    info = payload["rankings"]
    lines = ["网易云官方排行快照"]
    if info.get("days"):
        lines.append(f"快照 {info['from']} 至 {info['to']}，共 {info['days']} 天。")
    for n, item in enumerate(payload["items"], 1):
        lines.append(
            f"#{n} {item['taken_on']} {_who(item)}：本周 {_count(item['week_play_count'])}，累计 {_count(item['all_time_play_count'])}"
        )
    if not payload["items"]:
        lines.append("没有匹配的排行快照。")
    if payload["page"]["has_more"]:
        lines.append("未完")
    return "\n".join(lines)


def _estimated_line(item: dict) -> str:
    who = _who(item)
    kind = item["attribution"]
    if kind == "spread_across_gap":
        return f"{item['from_date']}..{item['to_date']} {who}：估计共 {item['estimated_plays']} 次，均摊约 {item['estimated_per_day']}/天（中间没有快照）"
    if kind == "clamped_reset":
        return f"{item['to_date']} {who}：累计次数下降，按 0 计"
    if kind == "snapshot_day":
        return f"{item['to_date']} {who}：估计 {item['estimated_plays']} 次"
    if item["status"] == "baseline":
        kind = "重新上榜，基线" if item["attribution"] == "reappeared" else "基线"
        return f"{item['to_date']} {who}：{kind}，累计 {_count(item['all_time_after'])}"
    if kind == "left_top_list":
        return f"{item['from_date']}..{item['to_date']} {who}：未知（掉出累计榜）"
    return f"{item['from_date']}..{item['to_date']} {who}：未知（累计次数缺失）"


def _estimated_text(payload: dict) -> str:
    lines = ["网易云累计播放估计（官方累计次数差值）"]
    for n, item in enumerate(payload["items"], 1):
        lines.append(f"#{n} {_estimated_line(item)}")
    if not payload["items"]:
        lines.append("没有匹配的累计快照，所以没有估计。")
    if payload["page"]["has_more"]:
        lines.append("未完")
    return "\n".join(lines)


def tool_definition(string: dict, dates: dict) -> tuple:
    return (
        "search_music",
        "查询网易云听歌记录",
        "Owner's NetEase CloudMusic listening. view=plays (default): individual plays newest first, with device and early skips. "
        "view=top: songs ranked by those per-play rows, plus NetEase's latest official all-time top 10. "
        "view=rankings: daily snapshots of the official weekly and all-time charts "
        "(taken_on, song, artists, week_play_count, all_time_play_count), filtered by snapshot date and song/artist. "
        "view=estimated: estimated plays from the difference of official all-time play_count between snapshots. "
        "That section is an estimate (estimated_plays.label), kept apart from per-play rows: a first snapshot is a baseline, "
        "missing snapshot days spread the difference across the gap, a falling count is clamped to 0, "
        "and a song that leaves the top list is unknown rather than zero. "
        "keyword matches song/artist/album for plays and top, and song/artist for rankings and estimated (| = any). "
        "Per-play coverage has gaps, and a looped song keeps only its last recent-play row.",
        {
            "view": {"type": "string", "enum": list(VIEWS)},
            "keyword": {
                **string,
                "description": "Literal substring. plays/top: song, artist or album. rankings/estimated: song or artist. | = any.",
            },
            **dates,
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
                "netease_all_time_top": {"type": "array"},
                "rankings": {"type": "object"},
                "estimated_plays": {"type": "object"},
            },
            "required": ["items", "coverage", "page"],
        },
    )
