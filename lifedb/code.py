"""Local SQLite adapter for the shared Code Mode runtime."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

from . import runtime
from .access import Access, reader_scope
from .mcp_common import LOCAL_TZ, connect_read_only


class QueryRun(runtime.QueryRun):
    def read(self, name, args):
        source = self.backend.sources[name]
        return self.fetch(name, args, source.help["parameters"], merge_page=source.merge_page)

    def read_page(self, name, args):
        try:
            with closing(connect_read_only(self.backend.paths[name])) as db:
                db.execute("BEGIN")
                page = self.backend.sources[name].search(db, args)
        except (sqlite3.Error, OSError) as e:
            raise ValueError(f"Cannot read {name}. Check status() and the local schema.") from e
        runtime.bounded_json(page, 512 * 1024, "Source page")
        return page

    def status(self):
        self.charge()
        summary = {}
        for name, source in self.backend.sources.items():
            if name not in self.catalog:
                summary[name] = {"status": "missing"}
                continue
            try:
                with closing(connect_read_only(self.backend.paths[name])) as db:
                    rows, newest = db.execute(source.stats).fetchone()
                if source.millis and newest is not None:
                    newest = datetime.fromtimestamp(newest / 1000, LOCAL_TZ).isoformat()
                summary[name] = {"status": "ok", "rows": rows, "newest": newest}
            except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError):
                summary[name] = {"status": "unreadable"}
        self.reads.append({"function": "status"})
        return {"datasets": summary}

    def contexts(self, message_ids, **kwargs):
        from .sources import messages

        self.charge()
        runtime.bounded_json([message_ids, kwargs], runtime.MAX_INPUT, "Arguments")
        with closing(connect_read_only(self.backend.paths["messages"])) as db:
            db.execute("BEGIN")
            value = messages.contexts(db, message_ids, **kwargs)
        runtime.bounded_json(value, 512 * 1024, "Context page")
        self.reads.append(
            {"function": "contexts", "rows": len(value["items"]), "missing": len(value["missing"])}
        )
        return value

    def overview(self, date=None, sources=None):
        from .timeline import timeline

        self.charge()
        value = timeline(
            self.backend.paths,
            self.now.date().isoformat() if date is None else date,
            sources,
            self.now,
            hourly=self.backend.hourly,
        )
        self.reads.append(
            {
                "function": "timeline",
                "rows": len(value["items"]),
                "coverage": {k: v["status"] for k, v in value["coverage"].items()},
            }
        )
        return value

    def exports(self):
        exports = {name: self.binding(name) for name in self.catalog}
        exports.update(super().exports(), timeline=self.overview, status=self.status)
        if "messages" in self.catalog:
            exports["contexts"] = self.contexts
        return exports


class CodeMode:
    def __init__(self, directory: Path, *, registry=None, readers=None):
        self.registry = registry
        # A registered table needs no native readers, even at import time.
        known = {}
        if registry is None or readers is not None:
            from .catalog import SOURCES

            known = SOURCES
        self.readers = reader_scope(registry, readers, known)
        self.sources = {n: s for n, s in known.items() if self.readers is None or n in self.readers}
        self.hourly = {n: s for n, s in self.sources.items() if s.hourly}
        root = Path(directory).expanduser().resolve(strict=True)
        if not root.is_dir():
            raise ValueError("Expected a directory of LifeDB indexes")
        self.paths = {n: root / s.filename for n, s in self.sources.items()}

    def _descriptions(self, available):
        result = {
            "timeline": {
                "description": "Activity by hour, including missing/unreadable sources. UTC+8.",
                "parameters": {"date": "YYYY-MM-DD", "sources": list(self.hourly)},
                "example": "timeline(date=yesterday)",
            },
            "around": {
                "description": "Make a time window on both sides of an instant.",
                "parameters": {"at": "ISO timestamp", "minutes": "1..1440 each side"},
                "example": "around('2026-04-08T09:15:00+08:00')",
            },
            "status": {
                "description": "Count, latest timestamp and availability per index.",
                "parameters": {},
                "example": "status()",
            },
            "contexts": {
                "description": "Same-chat windows sharing overlapping messages. Keep quotes distinct.",
                "parameters": {
                    "message_ids": "1..20 ids",
                    "before": "0..10",
                    "after": "0..10",
                    "max_chars": "1..1000",
                },
                "example": "contexts([m['id'] for m in messages(limit=3)['items']])",
            },
        }
        if "messages" not in available:
            del result["contexts"]
        for name in available:
            source = self.sources[name]
            params = dict(source.help["parameters"])
            if "since" in params and "until" in params:
                params["date"] = "YYYY-MM-DD in UTC+8, instead of since/until"
            if "cursor" in params:
                params["pages"] = "1..8, each counts as a read"
            result[name] = {**source.help, "parameters": params, "clock": source.clock}
        return result

    def access(self):
        return Access(self.registry, self.readers, self.hourly)

    def new_run(self):
        return QueryRun(self, self.available(), access=self.access())

    def available(self):
        return [n for n, p in self.paths.items() if p.is_file() and not p.is_symlink()]

    def discover(self, query=""):
        names = self.available()
        return self.access().discover(
            query,
            self._descriptions(names),
            sources={
                n: {"clock": s.clock, "available": n in names, "timeline": bool(s.hourly)}
                for n, s in self.sources.items()
            },
            unavailable=[k for k in self.sources if k not in names],
            usage="Call discover with a function name. Use keyword arguments. today/yesterday use UTC+8. [since,until). Last expression is JSON. Check reads for more pages.",
        )

    def execute(self, code):
        return self.new_run().execute(code)
