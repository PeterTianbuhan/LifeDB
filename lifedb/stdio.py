"""Newline-delimited MCP over stdio. Local by default, with optional host-selected routing."""

import json
import sys

from .code import INSTRUCTIONS
from .mcp_common import json_text
from .runtime import MAX_CODE


def tool(name, description, field, size, required):
    return {
        "name": name,
        "description": description,
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        "outputSchema": {"type": "object"},
        "inputSchema": {
            "type": "object",
            "properties": {field: {"type": "string", "maxLength": size}},
            "required": [field] if required else [],
            "additionalProperties": False,
        },
    }


TOOLS = [
    tool(
        "discover",
        "List query functions. Pass tables for SQL columns and availability, or sql for parameters.",
        "query",
        100,
        False,
    ),
    tool(
        "execute",
        "Run read-only Python with sql(). Last expression is JSON. 16 reads, 24 KiB result.",
        "code",
        MAX_CODE,
        True,
    ),
]
PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")


def handle(client, request):
    tag = {"jsonrpc": "2.0", "id": request.get("id") if isinstance(request, dict) else None}

    def error(code, text):
        return {**tag, "error": {"code": code, "message": text}}

    if (
        not isinstance(request, dict)
        or request.get("jsonrpc", "2.0") != "2.0"
        or not isinstance(request.get("method"), str)
    ):
        return error(-32600, "Invalid request")
    if "id" not in request:
        return None
    method = request["method"]
    params = request.get("params", {})
    if not isinstance(params, dict):
        return error(-32602, "Expected an object")
    if method == "initialize":
        version = params.get("protocolVersion")
        result = {
            "protocolVersion": version if version in PROTOCOLS else PROTOCOLS[0],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "lifedb", "version": "main"},
            "instructions": INSTRUCTIONS,
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        name = params.get("name")
        args = params.get("arguments", {})
        try:
            data = client.call(name, args)
            result = {"structuredContent": data, "content": [{"type": "text", "text": json_text(data)}]}
        except ValueError as exc:
            result = {"isError": True, "content": [{"type": "text", "text": str(exc)[:500]}]}
        except Exception:
            result = {
                "isError": True,
                "content": [
                    {
                        "type": "text",
                        "text": "Read failed. Inspect discover(query='tables') and source schemas.",
                    }
                ],
            }
    else:
        return error(-32601, "Unknown method")
    return {**tag, "result": result}


def serve(client):
    for line in sys.stdin:
        try:
            reply = client.routed(json.loads(line))
            if reply is not None:
                print(json_text(reply), flush=True)
        except (ValueError, RecursionError):
            print(
                json_text(
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Invalid JSON"}}
                ),
                flush=True,
            )
