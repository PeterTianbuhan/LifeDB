"""Optional host routing. A transport carries a whole query, never individual page reads."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Callable

from .mcp_common import json_text
from .runtime import MAX_CODE


def _query(request):
    """Rebuild a small envelope. Do not forward client metadata or unrelated tools."""
    if not isinstance(request, dict) or request.get("method") != "tools/call":
        return None
    if request.get("jsonrpc", "2.0") != "2.0" or type(request.get("id")) not in (str, int):
        return None
    params = request.get("params")
    if not isinstance(params, dict):
        return None
    name, args = params.get("name"), params.get("arguments", {})
    if not isinstance(args, dict):
        return None
    if name == "discover":
        term = args.get("query", "")
        if set(args) - {"query"} or not isinstance(term, str) or len(term) > 100:
            return None
    elif name == "execute":
        code = args.get("code")
        if set(args) != {"code"} or not isinstance(code, str) or not code.strip() or len(code) > MAX_CODE:
            return None
    else:
        return None
    clean = {"name": name, "arguments": dict(args)}
    meta = params.get("_meta")
    if isinstance(meta, dict) and meta.get("lifedb/reading") is True:
        clean["_meta"] = {"lifedb/reading": True}
    return {"jsonrpc": "2.0", "id": request["id"], "method": "tools/call", "params": clean}


def _fallback(response):
    """Mark partial availability in the MCP metadata and the tool's JSON payload."""
    result = response.get("result")
    if not isinstance(result, dict):
        return response
    result.setdefault("_meta", {})["lifedb/route"] = "local-fallback"
    if result.get("isError"):
        return response
    payload = result.get("structuredContent")
    blocks = result.get("content", [])
    text_only = len(blocks) == 1 and blocks[0].get("type") == "text"
    if payload is None and text_only:
        payload = json.loads(blocks[0]["text"])
    if isinstance(payload, dict):
        payload["served_by"] = "local-fallback"
        if text_only:
            blocks[0]["text"] = json_text(payload)
    return response


@dataclass(frozen=True)
class Route:
    """Configure on the trusted host. The transport owns authentication, deadlines and freshness.

    send(envelope) returns the matching MCP reply, or None for an unavailable node.
    Only opt into fallback if the local catalog is an authorized alternative.
    """

    send: Callable[[dict], dict | None]
    allow_local_fallback: bool = False

    def __call__(self, request, local):
        envelope = _query(request)
        if envelope is None:
            return local(request)

        def error(message):
            return {
                "jsonrpc": "2.0",
                "id": request["id"],
                "result": {"isError": True, "content": [{"type": "text", "text": message}]},
            }

        try:
            response = self.send(envelope)
        except OSError:
            response = None
        if response is None:
            if self.allow_local_fallback:
                return _fallback(local(request))
            return error("Query node unavailable. No local query was attempted.")
        if (
            not isinstance(response, dict)
            or response.get("jsonrpc", "2.0") != "2.0"
            or type(response.get("id")) is not type(request["id"])
            or response.get("id") != request["id"]
            or (isinstance(response.get("error"), dict) == isinstance(response.get("result"), dict))
        ):
            return error("Invalid query reply. No local query was attempted.")
        # Query errors must reach the caller unchanged. Do not replay on another node.
        return response
