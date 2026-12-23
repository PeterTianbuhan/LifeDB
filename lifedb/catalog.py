"""The complete set of local readers. A reader gets its own read-only connection."""

from collections.abc import Callable
from dataclasses import dataclass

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
from .sources.reader import hourly_counts


@dataclass(frozen=True)
class Source:
    name: str
    filename: str
    clock: str
    stats: str
    search: Callable
    help: dict
    hourly: Callable | None = None
    millis: bool = False
    definition: Callable | None = None
    merge_page: Callable | None = None


def indexed(name, filename, clock, index, search, define, fields, example, **options):
    table, column = index
    stats = f"SELECT count(*),max({column}) FROM {table}"
    options.setdefault("hourly", hourly_counts(table, column))
    string = {"type": "string"}
    _, _, description, params, _, _ = define(string, {"since": string, "until": string})
    help = {"description": description, "parameters": params, "returns": fields, "example": example}
    return Source(name, filename, clock, stats, search, help, definition=define, **options)


BUILTINS = (
    indexed(
        "messages",
        "messages.sqlite",
        "Time sent",
        ("messages", "sent_at"),
        messages.search,
        messages.definition,
        "id, sent_at, platform, chat_id, sender_id, sender, sender_text?, quoted?, forwarded?, unattributed?",
        "messages(keyword='看鸟', part='sender_text')",
    ),
    indexed(
        "highlights",
        "highlights.sqlite",
        "Time highlighted, not time spent reading",
        ("highlights", "marked_ms"),
        highlights.search,
        highlights.definition,
        "id, marked_at, book, quote, note",
        "highlights(limit=3)",
        millis=True,
    ),
    Source(
        "agents",
        "agents.sqlite",
        "Message time. Timeline counts user-role messages without mirrors.",
        "SELECT count(*),max(at) FROM dialogs WHERE kind='dialog' AND mirror=0",
        lambda db, args: agents.query(db, **args),
        agents.HELP,
        hourly_counts(
            "dialogs",
            "at",
            where="mirror=0 AND role='user' AND kind='dialog'",
            unit="user role, mirrors excluded",
        ),
    ),
    indexed(
        "commits",
        "commits.sqlite",
        "Git committer time. Deployment time is unknown.",
        ("commits", "committed_at"),
        commits.search,
        commits.definition,
        "repo, sha, subject, origin, authored_at, committed_at, mine?",
        "commits(date=yesterday)",
    ),
    indexed(
        "photos",
        "album.sqlite",
        "Capture time when present",
        (photos.TABLE, "captured"),
        photos.search,
        photos.definition,
        "id, taken_at?, kind, width, height, bytes, duration_ms?, favorite?",
        "photos(dated=False)",
        millis=True,
    ),
    indexed(
        "browsing",
        "browsing.sqlite",
        "Time visited",
        ("visits", "visited_at"),
        browsing.search_browsing,
        browsing.tool_definition,
        "visited_at, title, url, device, search_term?",
        "browsing(limit=3)",
    ),
    indexed(
        "music",
        "music.sqlite",
        "Play time. Rankings use snapshot dates.",
        ("plays", "played_at"),
        music.search_music,
        music.tool_definition,
        "played_at, song, artists, album or aggregates",
        "music(view='top')",
    ),
    indexed(
        "transactions",
        "finance.sqlite",
        "Time of payment",
        ("transactions", "occurred_at"),
        transactions.search_transactions,
        transactions.tool_definition,
        "occurred_at, transaction_id, direction, amount_yuan and totals",
        "transactions(date=yesterday)['totals']",
    ),
    indexed(
        "phone",
        "liferecord.sqlite",
        "Device event time. Status counts motion samples.",
        ("minutes", "t"),
        phone.search_liferecord,
        phone.tool_definition,
        "hour/day summaries or device events. Speech has no speaker attribution.",
        "phone(date=yesterday,view='hours')",
        hourly=phone.hourly,
        millis=True,
        merge_page=phone.merge_page,
    ),
)
SOURCES = {s.name: s for s in BUILTINS}
if len(SOURCES) != len(BUILTINS) or set(SOURCES) & {
    "around",
    "timeline",
    "status",
    "contexts",
    "today",
    "yesterday",
}:
    raise ValueError("Conflicting source names")
