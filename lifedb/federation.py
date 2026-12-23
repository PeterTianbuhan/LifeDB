"""A hub stores descriptions. Only a trusted channel can register or query a node."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .mcp_common import LOCAL_TZ, connect_read_only, json_text
from .registry import column, field_list, ident, inspect_table

MAX_REQUEST = 24 * 1024
MAX_REPLY = 520 * 1024
MAX_CATALOG = 128 * 1024


def command(argv):
    if not isinstance(argv, list) or not argv or not all(isinstance(s, str) and s for s in argv):
        raise ValueError("Expected a fixed command argument array")
    return tuple(argv)


def send(argv, request, timeout=10):
    payload = json_text(request).encode()
    if len(payload) > MAX_CATALOG or timeout <= 0:
        raise ValueError("Request too large or deadline exhausted")
    try:
        proc = subprocess.run(
            argv,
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
        raise ValueError("Node unavailable or malformed reply") from None
    if not isinstance(reply, dict) or not isinstance(reply.get("result"), dict):
        raise ValueError("Request refused. Check the node's catalog, permissions and filters.")
    return reply["result"]


def manifest(registry, clocks):
    """A full replacement. No paths, credentials, queries, examples or nested nodes."""
    if registry.hub is not None or not isinstance(clocks, dict):
        raise ValueError("Announce a local registry only")
    result = {}
    for name, (path, table, fields, description) in registry.snapshot().tables.items():
        spec = {"fields": fields, "description": description}
        if name in clocks:
            key = clocks[name]
            col = column(key, fields)
            if path.is_file():
                with closing(connect_read_only(path)) as db:
                    db.execute("BEGIN")
                    if inspect_table(db, table, fields) != fields:
                        raise ValueError("Registration changed")
                    first, last = db.execute(
                        f'SELECT (SELECT MIN({col}) FROM "{table}"), (SELECT MAX({col}) FROM "{table}")'
                    ).fetchone()
                    spec["range"] = {"field": key, "from": first, "to": last}
        result[name] = spec
    return result


def validate(tables):
    if not isinstance(tables, dict) or len(tables) > 128:
        raise ValueError("Invalid table catalog")
    for name, desc in tables.items():
        ident(name)
        if not isinstance(desc, dict) or set(desc) - {"fields", "description", "range"}:
            raise ValueError("Unexpected table metadata")
        if not isinstance(desc.get("description"), str) or not isinstance(desc.get("fields"), dict):
            raise ValueError("Invalid description")
        fields = desc["fields"]
        field_list(list(fields))
        if not all(isinstance(v, str) and len(v) <= 128 for v in fields.values()):
            raise ValueError("Invalid field types")
        if "range" in desc:
            span = desc["range"]
            if not isinstance(span, dict) or set(span) != {"field", "from", "to"}:
                raise ValueError("Invalid time range")
            column(span["field"], fields)
            for v in (span["from"], span["to"]):
                if v is not None and type(v) not in (int, float):
                    if not isinstance(v, str) or len(v) > 64:
                        raise ValueError("Time bounds must be numeric or ISO timestamps")
                    datetime.fromisoformat(v)
    if len(json_text(tables).encode()) > MAX_CATALOG:
        raise ValueError("Catalog too large")


def announce(registry, config):
    settings = json.loads(Path(config).read_text(encoding="utf8"))
    if not isinstance(settings, dict) or set(settings) - {"command", "clocks"}:
        raise ValueError("Expected a registration command and optional clock fields")
    tables = manifest(registry, settings.get("clocks", {}))
    validate(tables)
    ack = send(command(settings.get("command")), tables)
    if ack.get("accepted") != len(tables):
        raise ValueError("Hub did not confirm the registration")
    return ack


@dataclass(frozen=True)
class Node:
    name: str
    argv: tuple[str, ...]
    tables: dict

    def describe(self, deadline):
        # One status check per node regardless of the number of registered tables.
        try:
            reply = send(self.argv, {"op": "status"}, deadline - time.monotonic())
            current = reply["tables"]
            if not isinstance(current, dict):
                raise ValueError("Invalid node status")
        except (ValueError, KeyError):
            current = None
        result = {}
        for name, spec in self.tables.items():
            live = current.get(name) if current is not None else None
            item = dict(spec, node=self.name, mounted=True, available=False)
            if current is None:
                item["warning"] = "Node unavailable. Showing last registration."
            elif not isinstance(live, dict) or live.get("fields") != spec["fields"]:
                item["warning"] = "Registration changed. Republish the node."
            else:
                item["available"] = live.get("available") is True
            result[name] = item
        return result

    def select(self, name, fields, options, timeout):
        return send(
            self.argv,
            dict(op="select", table=name, fields=fields, options=options, schema=self.tables[name]["fields"]),
            timeout,
        )


class Hub:
    def __init__(self, directory):
        directory = Path(directory).expanduser().resolve(strict=True)
        self.routes = directory / "routes.json"
        self.path = directory / "directory.sqlite"

    def channels(self):
        routes = json.loads(self.routes.read_text(encoding="utf8"))
        if not isinstance(routes, dict) or len(routes) > 32:
            raise ValueError("Expected up to 32 trusted nodes")
        return {ident(name): command(argv) for name, argv in routes.items()}

    def receive(self, node, payload):
        # The authenticated receiver fixes the node name. It never comes from the payload.
        if ident(node) not in self.channels() or len(payload) > MAX_CATALOG or self.path.is_symlink():
            raise ValueError("Unknown node or invalid registration")
        tables = json.loads(payload)
        validate(tables)
        stamp = datetime.now(LOCAL_TZ).isoformat(timespec="seconds")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS directory(name TEXT PRIMARY KEY,node TEXT,info TEXT)")
            db.execute("DELETE FROM directory WHERE node=?", (node,))
            # A name collision rolls back the whole announcement, including the DELETE.
            db.executemany(
                "INSERT INTO directory VALUES(?,?,?)",
                ((name, node, json_text(dict(spec, registered_at=stamp))) for name, spec in tables.items()),
            )
        return {"accepted": len(tables)}

    def nodes(self):
        routes = self.channels()
        by_node = {}
        if self.path.exists():
            with closing(connect_read_only(self.path)) as db:
                for name, node, info in db.execute("SELECT name,node,info FROM directory ORDER BY name"):
                    if node in routes:
                        by_node.setdefault(node, {})[ident(name)] = json.loads(info)
        return [Node(n, routes[n], tables) for n, tables in by_node.items()]


def respond(registry, payload):
    """Both node and coordinator use the same read-only table implementation."""
    from .runtime import MAX_INPUT, bounded_json

    if len(payload) > MAX_REQUEST or registry.hub is not None:
        raise ValueError("Invalid table request")
    req = json.loads(payload)
    snap = registry.snapshot()
    if req == {"op": "status"}:
        return {"tables": snap.describe()}
    if not isinstance(req, dict) or set(req) != {"op", "table", "fields", "options", "schema"}:
        raise ValueError("Only node status and table selection are supported")
    name = req["table"]
    if (
        req["op"] != "select"
        or ident(name) not in snap.tables
        or not isinstance(req["options"], dict)
        or req["schema"] != snap.tables[name][2]
    ):
        raise ValueError("Unknown table or stale registration")
    bounded_json([name, req["fields"], req["options"]], MAX_INPUT, "Arguments")
    page = snap.read_local(name, req["fields"], req["options"])
    bounded_json(page, 512 * 1024, "Source page")
    return page


def exchange(handler, maximum, source, target):
    try:
        result = handler(source.read(maximum + 1))
        reply = json_text({"result": result}).encode()
        if len(reply) > MAX_REPLY:
            raise ValueError("Response too large")
    except Exception:
        reply = b'{"error":"request failed"}'
    target.write(reply + b"\n")
    target.flush()
