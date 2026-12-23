"""Small shared contract for time ranges and keyset pagination."""

from __future__ import annotations

from datetime import datetime

from ..mcp_common import (
    LOCAL_TZ,
    decode_cursor,
    encode_cursor,
    filters,
    int_arg,
    json_text,
    scope_hash,
    string_arg,
)


def definition(name, title, description, properties):
    return (
        "search_" + name,
        title,
        description,
        {
            **properties,
            "order": {"type": "string", "enum": ["asc", "desc"], "default": "desc"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
            "cursor": {"type": "string", "maxLength": 4096},
        },
        [],
        {"type": "object", "required": ["items", "page", "coverage"]},
    )


def text(payload):
    return json_text(payload)


def flag(args, key):
    value = args.get(key)
    if value is not None and type(value) is not bool:
        raise ValueError(f"{key} must be a boolean")
    return value


def instant(ms):
    if ms is None:
        return None
    return datetime.fromtimestamp(ms / 1000, LOCAL_TZ).isoformat(timespec="milliseconds")


def _ceiling_ms(iso):
    # [since, until) retains the same semantics for sub-millisecond input.
    dt = datetime.fromisoformat(iso)
    return int(dt.replace(microsecond=0).timestamp()) * 1000 + (dt.microsecond + 999) // 1000


def page(db, args, *, name, table, columns, clock, identity, match, render, coverage, millis=False):
    """SQL fragments below are built-in constants, never supplied by the caller.

    Timestamps without an event (manual marks, unknown capture dates) sort first
    in ascending order and last in descending order. Date filters exclude them.
    """
    bounds = filters(args, ("since", "until"))
    limit = int_arg(args, "limit", 10, 1, 50)
    order = string_arg(args, "order") or "desc"
    if order not in ("asc", "desc"):
        raise ValueError("order must be asc or desc")
    scope = scope_hash(name, {k: v for k, v in args.items() if k not in ("limit", "cursor")})
    cursor = decode_cursor(args, scope, (int if millis else str, str))
    parts, params = [], []
    for predicate, value in match:
        if value is not None:
            parts.append(predicate)
            if isinstance(value, tuple):
                params.extend(value)
            else:
                params.append(value)
    for k, op in (("since", ">="), ("until", "<")):
        if k in bounds:
            parts.append(f"{clock} {op} ?")
            params.append(
                _ceiling_ms(bounds[k])
                if millis
                else datetime.fromisoformat(bounds[k]).isoformat(timespec="microseconds")
            )
    sort = f"coalesce({clock}, 0)" if millis else clock
    if cursor:
        if None in cursor or (millis and not 0 <= cursor[0] < 2**63):
            raise ValueError("Invalid cursor")
        op = ">" if order == "asc" else "<"
        parts.append(f"({sort},{identity}) {op} (?,?)")
        params.extend(cursor)
    where = " AND ".join(parts) or "1"
    rows = db.execute(
        f"SELECT {columns}, {sort} AS _at, {identity} AS _id FROM {table} WHERE {where} "
        f"ORDER BY _at {order}, _id {order} LIMIT ?",
        [*params, limit + 1],
    ).fetchall()
    more = len(rows) > limit
    rows = rows[:limit]
    return {
        "items": [render(row) for row in rows],
        "coverage": coverage,
        "page": {
            "returned": len(rows),
            "has_more": more,
            "next_cursor": encode_cursor(scope, [rows[-1]["_at"], rows[-1]["_id"]]) if more else None,
        },
    }
