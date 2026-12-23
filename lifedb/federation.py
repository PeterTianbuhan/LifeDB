"""A one-shot, table-only stdio transport. Only the operator supplies an argv."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .mcp_common import json_text

MAX_REQUEST = 24 * 1024
MAX_REPLY = 520 * 1024


@dataclass(frozen=True)
class Mount:
    command: tuple[str, ...]
    table: str

    def request(self, op, *, timeout=5, **args):
        payload = json_text({"op": op, "table": self.table, **args}).encode()
        if len(payload) > MAX_REQUEST or timeout <= 0:
            raise ValueError("Invalid request size or exhausted deadline")
        try:
            proc = subprocess.run(
                self.command,
                input=payload,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=min(timeout, 10),
                check=True,
            )
            if len(proc.stdout) > MAX_REPLY:
                raise ValueError("Oversized reply")
            reply = json.loads(proc.stdout)
        except (OSError, subprocess.SubprocessError, ValueError, RecursionError):
            raise ValueError("Source unavailable or malformed reply") from None
        if not isinstance(reply, dict) or not isinstance(reply.get("result"), dict):
            raise ValueError("Source declined the request. Check fields, filters and source availability.")
        return reply["result"]


def load_mounts(path):
    """This configuration can launch programs. Never load it from guest inputs or an index."""
    if path is None:
        return {}
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not 1 <= len(data) <= 32:
        raise ValueError("Expected a mapping of source aliases to table endpoints")
    result = {}
    for alias, entry in data.items():
        if not isinstance(entry, dict) or set(entry) != {"command", "table"}:
            raise ValueError("A mount requires a command and table")
        argv = entry["command"]
        if not isinstance(argv, list) or not argv or not all(isinstance(s, str) and s for s in argv):
            raise ValueError("command must be an argument array")
        result[alias] = Mount(tuple(argv), entry["table"])
    return result


def respond(registry, payload):
    """Only this machine's registered columns. No script execution or nested mounts."""
    from .runtime import QueryRun

    if len(payload) > MAX_REQUEST:
        raise ValueError("Request too large")
    req = json.loads(payload)
    if not isinstance(req, dict) or registry.mounts:
        raise ValueError("Invalid table request")
    snap = registry.snapshot()
    table = req.get("table")
    if not isinstance(table, str) or table not in snap.tables:
        raise ValueError("Unknown table")
    if req.get("op") == "describe" and set(req) == {"op", "table"}:
        return snap.describe()[table]
    if (
        req.get("op") == "select"
        and set(req) == {"op", "table", "fields", "options"}
        and isinstance(req["options"], dict)
    ):
        return snap.select(QueryRun(None, {}), table, req["fields"], **req["options"])
    raise ValueError("Only describe and select requests are supported")


def serve_table(registry, source, target):
    try:
        result = respond(registry, source.read(MAX_REQUEST + 1))
        reply = json_text({"result": result}).encode()
        if len(reply) > MAX_REPLY:
            raise ValueError("Response too large")
    except Exception:
        reply = b'{"error":"table request failed"}'
    target.write(reply + b"\n")
    target.flush()
