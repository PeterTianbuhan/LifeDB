"""Argument parsing, cursors and JSON helpers shared by the MCP query modules."""

from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

LOCAL_TZ = timezone(timedelta(hours=8))


def json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def clip(value: Any, length: int = 120) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= length else text[: length - 1] + "…"


def string_arg(args: dict, key: str, maximum: int = 512, required: bool = False) -> str | None:
    value = args.get(key)
    if value is None:
        if required:
            raise ValueError(f"{key} is required")
        return None
    if not isinstance(value, str) or len(value) > maximum:
        raise ValueError(f"{key} must be a string of at most {maximum} characters")
    value = value.strip()
    if required and not value:
        raise ValueError(f"{key} is required")
    return value or None


def int_arg(args: dict, key: str, default: int, minimum: int, maximum: int) -> int:
    value = args.get(key, default)
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{key} must be an integer from {minimum} to {maximum}")
    return value


def read_only_uri(path: Path) -> str:
    if not path.is_file() or path.is_symlink():
        raise ValueError("The canonical index is not available yet; check status().")
    return path.resolve().as_uri() + "?mode=ro"


def connect_read_only(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(read_only_uri(path), uri=True, timeout=5)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only = ON")
    connection.execute("PRAGMA trusted_schema = OFF")
    connection.execute("PRAGMA busy_timeout = 5000")
    deadline = time.monotonic() + 8
    connection.set_progress_handler(lambda: int(time.monotonic() > deadline), 20000)
    return connection


def like(value: str) -> str:
    return "%" + value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def normalized_time(value: str) -> str:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=LOCAL_TZ)
        return parsed.astimezone(LOCAL_TZ).isoformat()
    except ValueError as exc:
        raise ValueError(
            "Dates must be YYYY-MM-DD or ISO timestamps; since is inclusive and until is exclusive."
        ) from exc


def filters(args: dict, keys: tuple[str, ...]) -> dict:
    result = {key: value for key in keys if (value := string_arg(args, key)) is not None}
    for key in ("since", "until"):
        if key in result:
            result[key] = normalized_time(result[key])
    if result.get("since") and result.get("until") and result["since"] >= result["until"]:
        raise ValueError("since must be earlier than until")
    return result


def scope_hash(tool: str, values: dict) -> str:
    return hashlib.sha256(
        json.dumps([tool, values], sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()[:24]


def encode_cursor(scope: str, key: list) -> str:
    return (
        base64.urlsafe_b64encode(json_text({"v": 1, "scope": scope, "key": key}).encode())
        .decode()
        .rstrip("=")
    )


class CursorScopeError(ValueError):
    pass


def decode_cursor(args: dict, scope: str, types: tuple[type, ...]) -> list | None:
    value = string_arg(args, "cursor", 4096)
    if not value:
        return None
    try:
        data = json.loads(base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True))
        key = data["key"]
        if data["v"] != 1 or not isinstance(key, list) or len(key) != len(types):
            raise ValueError()
        for item, expected in zip(key, types):
            if item is not None and (
                type(item) is not expected or (isinstance(item, str) and len(item) > 512)
            ):
                raise ValueError()
    except (ValueError, TypeError, KeyError, UnicodeDecodeError) as exc:
        raise ValueError(
            "Invalid cursor or changed filters. Reuse next_cursor with the same filters, or omit cursor to start over."
        ) from exc
    if data.get("scope") != scope:
        raise CursorScopeError(
            "Cursor scope mismatch. Keep the original filters, order, view and group_ids; the index or group membership may also have changed."
        )
    return key
