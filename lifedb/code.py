"""Local SQLite adapter for the shared Code Mode runtime."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

from . import runtime
from .access import Access, reader_scope
from .catalog import HOURLY, SOURCES, functions
from .mcp_common import LOCAL_TZ, connect_read_only
from .sources import messages
from .timeline import timeline


class QueryRun(runtime.QueryRun):
    def read_page(self, name, args):
        try:
            with closing(connect_read_only(self.backend.paths[name])) as db:
                db.execute("BEGIN")
                page = SOURCES[name].search(db, args)
        except (sqlite3.Error, OSError) as e:
            raise ValueError(f"Cannot read {name}. Check status() and the local schema.") from e
        runtime.bounded_json(page, 512 * 1024, "Source page")
        return page

    def status(self):
        self.charge()
        summary = {}
        for name, source in SOURCES.items():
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
        self.charge()
        value = timeline(
            self.backend.paths,
            self.now.date().isoformat() if date is None else date,
            sources,
            self.now,
            hourly=HOURLY,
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
        exports = {name: self.binding(name) for name in SOURCES if name in self.catalog}
        helpers = {
            "timeline": self.overview,
            "around": runtime.around,
            "contexts": self.contexts,
            "status": self.status,
        }
        exports.update({k: v for k, v in helpers.items() if k in self.catalog})
        return exports


class CodeMode:
    def __init__(self, directory: Path, *, registry=None, readers=None):
        self.registry = registry
        self.readers = reader_scope(registry, readers, SOURCES)
        root = Path(directory).expanduser().resolve(strict=True)
        if not root.is_dir():
            raise ValueError("Expected a directory of LifeDB indexes")
        self.paths = {
            name: root / s.filename
            for name, s in SOURCES.items()
            if self.readers is None or name in self.readers
        }

    def access(self):
        return Access(self.registry, self.readers, HOURLY)

    def new_run(self):
        return QueryRun(self, functions(self.available()), access=self.access())

    def available(self):
        return [n for n, p in self.paths.items() if p.is_file() and not p.is_symlink()]

    def discover(self, query=""):
        names = self.available()
        return self.access().discover(
            query,
            functions(names),
            sources={
                n: {"clock": s.clock, "available": n in names, "timeline": bool(s.hourly)}
                for n, s in SOURCES.items()
            },
            unavailable=[k for k in SOURCES if k not in names],
            usage="Call discover with a function name. Use keyword arguments. today/yesterday use UTC+8. [since,until). Last expression is JSON. Check reads for more pages.",
        )

    def execute(self, code):
        return self.new_run().execute(code)
