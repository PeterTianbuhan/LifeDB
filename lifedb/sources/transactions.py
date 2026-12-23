from __future__ import annotations

import json
import sqlite3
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

DIRECTIONS = {"expense": "支出", "income": "收入", "neutral": "/"}
LABELS = {"支出": "支出", "收入": "收入", "/": "中性"}
TEXT_FIELDS = ("counterparty", "product", "note", "transaction_type", "status", "payment_method")
MAX_LIMIT = 100


def yuan(fen: int) -> str:
    return f"{fen // 100}.{fen % 100:02d}"


def coverage(connection: sqlite3.Connection) -> dict[str, Any]:
    rows = connection.execute("SELECT metadata_json FROM imports").fetchall()
    periods = []
    for (raw,) in rows:
        try:
            meta = json.loads(raw)
            periods.append((meta["period_start"], meta["period_end"], meta["exported_at"]))
        except (TypeError, ValueError, KeyError):
            continue
    if not periods:
        return {"exports": 0}
    return {
        "exports": len(periods),
        "from": min(p[0] for p in periods),
        "to": max(p[1] for p in periods),
        "latest_export_at": max(p[2] for p in periods),
    }


def amount_arg(args: dict, key: str) -> int | None:
    value = args.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 10_000_000:
        raise ValueError(f"{key} must be a number of yuan from 0 to 10000000")
    return round(value * 100)


def search_transactions(connection: sqlite3.Connection, args: dict) -> dict[str, Any]:
    keyword = string_arg(args, "keyword", 200)
    direction = string_arg(args, "direction", 16)
    if direction is not None and direction not in DIRECTIONS:
        raise ValueError("direction must be expense, income or neutral")
    since, until = (
        normalized_time(v) if (v := string_arg(args, k, 64)) else None for k in ("since", "until")
    )
    low, high = amount_arg(args, "min_amount"), amount_arg(args, "max_amount")
    order = string_arg(args, "order", 8) or "desc"
    if order not in ("asc", "desc"):
        raise ValueError("order must be asc or desc")
    limit = int_arg(args, "limit", 30, 1, MAX_LIMIT)
    filters = {
        "keyword": keyword,
        "direction": direction,
        "since": since,
        "until": until,
        "min": low,
        "max": high,
        "order": order,
    }
    scope = scope_hash("search_transactions", filters)
    cursor = decode_cursor(args, scope, (str, str))

    clauses, params = [], []
    if keyword:
        # Any of |-separated words, each a literal substring of the text fields.
        words = [w.strip() for w in keyword.split("|") if w.strip()][:12]
        if not words:
            raise ValueError("keyword is empty")
        fields = " OR ".join(f"json_extract(record_json,'$.{f}') LIKE ? ESCAPE '\\'" for f in TEXT_FIELDS)
        clauses.append("(" + " OR ".join(f"({fields})" for _ in words) + ")")
        params.extend(like(w) for w in words for _ in TEXT_FIELDS)
    if direction:
        clauses.append("direction=?")
        params.append(DIRECTIONS[direction])
    for value, op in ((since, ">="), (until, "<")):
        if value:
            clauses.append(f"occurred_at {op} ?")
            params.append(value)
    for value, op in ((low, ">="), (high, "<=")):
        if value is not None:
            clauses.append(f"amount_fen {op} ?")
            params.append(value)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    totals = connection.execute(
        f"SELECT direction,COUNT(*),COALESCE(SUM(amount_fen),0) FROM transactions{where} GROUP BY direction",
        params,
    ).fetchall()
    page_clauses, page_params = list(clauses), list(params)
    if cursor:
        op = "<" if order == "desc" else ">"
        page_clauses.append(f"(occurred_at,transaction_id) {op} (?,?)")
        page_params.extend(cursor)
    page_where = (" WHERE " + " AND ".join(page_clauses)) if page_clauses else ""
    rows = connection.execute(
        f"SELECT occurred_at,transaction_id,direction,amount_fen,record_json FROM transactions{page_where} "
        f"ORDER BY occurred_at {order},transaction_id {order} LIMIT ?",
        page_params + [limit + 1],
    ).fetchall()
    more = len(rows) > limit
    rows = rows[:limit]
    items = []
    for occurred_at, transaction_id, kind, fen, raw in rows:
        record = json.loads(raw)
        item = {
            "transaction_id": transaction_id,
            "occurred_at": occurred_at,
            "direction": LABELS.get(kind, kind),
            "amount_yuan": yuan(fen),
        }
        item.update({f: record[f] for f in TEXT_FIELDS if record.get(f) not in (None, "", "/")})
        items.append(item)
    summary = {
        LABELS.get(kind, kind): {"count": count, "amount_yuan": yuan(fen)} for kind, count, fen in totals
    }
    return {
        "items": items,
        "totals": summary,
        "coverage": coverage(connection),
        "page": {
            "returned": len(items),
            "has_more": more,
            "next_cursor": encode_cursor(scope, [rows[-1][0], rows[-1][1]]) if more else None,
        },
    }


def tool_definition(string: dict, dates: dict) -> tuple:
    amount = {"type": "number", "minimum": 0, "maximum": 10000000}
    return (
        "search_transactions",
        "查询微信支付账单",
        "Owner's WeChat Pay bill (official export): spending, income, transfers, red packets, refunds. "
        "Returns matching rows newest first plus count/amount totals by direction for ALL matches, and the exported coverage period; "
        "dates outside it are unknown, not zero. Refunds are separate income rows, so totals are not net spending. "
        "Match a payment to a chat by time using messages().",
        {
            "keyword": {
                **string,
                "description": "Literal substring of counterparty/product/note/type/status; | = any (美团|饿了么).",
            },
            "direction": {"type": "string", "enum": list(DIRECTIONS)},
            **dates,
            "min_amount": {**amount, "description": "Yuan, inclusive."},
            "max_amount": {**amount, "description": "Yuan, inclusive."},
            "order": {"type": "string", "enum": ["desc", "asc"]},
            "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIMIT},
            "cursor": {"type": "string", "maxLength": 4096},
        },
        [],
        {
            "type": "object",
            "properties": {
                "items": {"type": "array"},
                "totals": {"type": "object"},
                "coverage": {"type": "object"},
                "page": {"type": "object"},
            },
            "required": ["items", "totals", "coverage", "page"],
        },
    )
