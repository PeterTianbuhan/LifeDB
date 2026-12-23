"""Separate sender-authored text, quotations and forwarded messages in existing chat archives."""

import json


def sender_prefix(text, sender_id, chat_id):
    """Length of the WeChat group "<sender id>:\n" header the source puts before bodies."""
    for identity in (sender_id, chat_id):
        if identity and text.startswith(identity + ":\n"):
            return len(identity) + 2
    return 0


def message_parts(row):
    """Never infer authorship from a display string, chat name, raw XML or media metadata."""
    try:
        data = json.loads(row["content_json"])
    except (TypeError, ValueError, RecursionError):
        data = None
    data = data if isinstance(data, dict) else {}
    body = data.get("text")
    body = body.strip() if isinstance(body, str) else ""
    body = body[sender_prefix(body, row["sender_id"], row["conversation_id"]) :]
    kind = row["message_kind"]
    if kind == "text":
        return "plain", {"sender_text": body}
    if kind in ("chat_history", "forward", "forwarded"):
        return "forward", {"forwarded": body}
    fields = data.get("fields")
    if kind == "quote" and isinstance(fields, dict):

        def first(key):
            values = fields.get(key)
            return values[0] if isinstance(values, list) and values and isinstance(values[0], str) else ""

        if first("title") or first("content"):
            return "reply", {
                "sender_text": first("title"),
                "quoted": first("content"),
                "quoted_sender": first("displayname"),
            }
    return "other", {"unattributed": body}
