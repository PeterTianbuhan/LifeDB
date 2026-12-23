"""Read a local SQLite ledger. Only project the fields declared below."""

from ..mcp_common import string_arg
from . import reader


def definition(string, dates):
    return reader.definition(
        "highlights",
        "读书划线",
        "Search book titles, excerpts and personal notes by literal keyword. "
        "The timestamp records a highlight. A quoted passage need not be the reader's opinion.",
        {**dates, "id": string, "keyword": string},
    )


def search(db, args):
    keyword = string_arg(args, "keyword")
    match = [
        ("id=?", string_arg(args, "id")),
        ("(instr(book,?) OR instr(quote,?) OR instr(note,?))", (keyword,) * 3 if keyword else None),
    ]
    total, first, last = db.execute(
        "SELECT COUNT(*), MIN(marked_ms), MAX(marked_ms) FROM highlights"
    ).fetchone()

    def item(row):
        return {
            "id": row["id"],
            "marked_at": reader.instant(row["marked_ms"]),
            "book": row["book"],
            "quote": row["quote"],
            "note": row["note"],
        }

    return reader.page(
        db,
        args,
        name="highlights",
        table="highlights",
        columns="id,marked_ms,book,quote,note",
        identity="id",
        clock="marked_ms",
        millis=True,
        match=match,
        render=item,
        coverage={"rows": total, "from": reader.instant(first), "to": reader.instant(last)},
    )
