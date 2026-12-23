"""The complete set of local readers. A reader gets its own read-only connection."""

from dataclasses import dataclass
from typing import Callable

from .sources import (
    agents,
    browsing,
    commits,
    highlights,
    messages,
    music,
    phone,
    photos,
    transactions,
)


@dataclass(frozen=True)
class Source:
    name: str
    filename: str
    clock: str
    stats: str
    search: Callable
    help: dict
    hourly: tuple[str, str] | None = None
    millis: bool = False
    definition: Callable | None = None


def indexed(name, filename, clock, stats, search, define, fields, example, hourly, millis=False):
    string = {"type": "string"}
    _, _, description, params, _, _ = define(string, {"since": string, "until": string})
    help = {"description": description, "parameters": params, "returns": fields, "example": example}
    return Source(name, filename, clock, stats, search, help, hourly, millis, define)


BUILTINS = (
    indexed(
        "messages",
        "messages.sqlite",
        "Time sent",
        "SELECT count(*),max(sent_at) FROM messages",
        messages.search,
        messages.definition,
        "id, sent_at, platform, chat_id, sender_id, sender, sender_text?, quoted?, forwarded?, unattributed?",
        "messages(keyword='看鸟', part='sender_text')",
        ("messages", "sent_at"),
    ),
    indexed(
        "highlights",
        "highlights.sqlite",
        "Time highlighted, not time spent reading",
        "SELECT count(*),max(marked_ms) FROM highlights",
        highlights.search,
        highlights.definition,
        "id, marked_at, book, quote, note",
        "highlights(limit=3)",
        ("highlights", "marked_ms"),
        True,
    ),
    Source(
        "agents",
        "agents.sqlite",
        "Message time. Timeline counts user-role messages without mirrors.",
        "SELECT count(*),max(at) FROM dialogs WHERE kind='dialog' AND mirror=0",
        lambda db, args: agents.query(db, **args),
        agents.HELP,
        ("dialogs", "at"),
    ),
    indexed(
        "commits",
        "commits.sqlite",
        "Git committer time. Deployment time is unknown.",
        "SELECT count(*),max(committed_at) FROM commits",
        commits.search,
        commits.definition,
        "repo, sha, subject, origin, authored_at, committed_at, mine?",
        "commits(date=yesterday)",
        ("commits", "committed_at"),
    ),
    indexed(
        "photos",
        "album.sqlite",
        "Capture time when present",
        f"SELECT count(*),max(captured) FROM {photos.TABLE}",
        photos.search,
        photos.definition,
        "id, taken_at?, kind, width, height, bytes, duration_ms?, favorite?",
        "photos(dated=False)",
        (photos.TABLE, "captured"),
        True,
    ),
    indexed(
        "browsing",
        "browsing.sqlite",
        "Time visited",
        "SELECT count(*),max(visited_at) FROM visits",
        browsing.search_browsing,
        browsing.tool_definition,
        "visited_at, title, url, device, search_term?",
        "browsing(limit=3)",
        ("visits", "visited_at"),
    ),
    indexed(
        "music",
        "music.sqlite",
        "Play time. Rankings use snapshot dates.",
        "SELECT count(*),max(played_at) FROM plays",
        music.search_music,
        music.tool_definition,
        "played_at, song, artists, album or aggregates",
        "music(view='top')",
        ("plays", "played_at"),
    ),
    indexed(
        "transactions",
        "finance.sqlite",
        "Time of payment",
        "SELECT count(*),max(occurred_at) FROM transactions",
        transactions.search_transactions,
        transactions.tool_definition,
        "occurred_at, transaction_id, direction, amount_yuan and totals",
        "transactions(date=yesterday)['totals']",
        ("transactions", "occurred_at"),
    ),
    indexed(
        "phone",
        "liferecord.sqlite",
        "Device event time. Status counts motion samples.",
        "SELECT count(*),max(t) FROM minutes",
        phone.search_liferecord,
        phone.tool_definition,
        "hour/day summaries or device events. Speech has no speaker attribution.",
        "phone(date=yesterday,view='hours')",
        ("minutes", "t"),
        True,
    ),
)
SOURCES = {s.name: s for s in BUILTINS}
HOURLY = {s.name: s for s in BUILTINS if s.hourly}
HELPERS = {
    "timeline": dict(
        description="Activity by hour, including missing/unreadable sources. UTC+8.",
        parameters={"date": "YYYY-MM-DD", "sources": list(HOURLY)},
        example="timeline(date=yesterday)",
    ),
    "around": dict(
        description="Make a time window on both sides of an instant.",
        parameters={"at": "ISO timestamp", "minutes": "1..1440 each side"},
        example="around('2026-04-08T09:15:00+08:00')",
    ),
    "status": dict(
        description="Count, latest timestamp and availability per index.", parameters={}, example="status()"
    ),
    "contexts": dict(
        description="Same-chat windows sharing overlapping messages. Keep quotes distinct.",
        parameters={"message_ids": "1..20 ids", "before": "0..10", "after": "0..10", "max_chars": "1..1000"},
        example="contexts([m['id'] for m in messages(limit=3)['items']])",
    ),
}
if len(SOURCES) != len(BUILTINS) or set(SOURCES) & (set(HELPERS) | {"today", "yesterday"}):
    raise ValueError("Conflicting source names")


def functions(available):
    result = {name: help for name, help in HELPERS.items() if name != "contexts" or "messages" in available}
    for name in available:
        source = SOURCES[name]
        params = dict(source.help["parameters"])
        if "since" in params and "until" in params:
            params["date"] = "YYYY-MM-DD in UTC+8, instead of since/until"
        if "cursor" in params:
            params["pages"] = "1..8, each counts as a read"
        result[name] = {**source.help, "parameters": params, "clock": source.clock}
    return result
