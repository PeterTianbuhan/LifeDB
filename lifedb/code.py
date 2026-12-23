"""Bounded Code Mode evaluation in a fresh Monty process per request."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

from .catalog import SOURCES, functions
from .mcp_common import LOCAL_TZ, clip, connect_read_only, int_arg, normalized_time
from .sources import messages
from .timeline import day_range, timeline

MAX_CODE = 8000
MAX_CALLS = 16
MAX_RESULT = 24576
MAX_INPUT = 16384
LIMITS = {
    "max_feed_duration_secs": 1.5,
    "max_turn_duration_secs": 1.0,
    "max_memory": 16 * 1024 * 1024,
    "max_suspensions": 64,
    "max_recursion_depth": 64,
    "max_total_sleep_secs": 0.0,
}


def around(at: str, minutes: int = 10) -> dict:
    if not isinstance(at, str) or len(at) > 64:
        raise ValueError("at must be an ISO timestamp")
    center = datetime.fromisoformat(normalized_time(at))
    offset = timedelta(minutes=int_arg({"minutes": minutes}, "minutes", 10, 1, 1440))
    return {"since": (center - offset).isoformat(), "until": (center + offset).isoformat()}


def _bounded_json(value, maximum, label):
    """Bound even shared/repeated containers before creating a host-side string."""
    size = 0
    try:
        for piece in json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":")).iterencode(
            value
        ):
            size += len(piece.encode("utf-8"))
            if size > maximum:
                break
    except (ValueError, TypeError, OverflowError, RecursionError):
        raise ValueError(
            f"{label} must be JSON-compatible; use strings, lists and plain dictionaries."
        ) from None
    if size > maximum:
        raise ValueError(
            f"{label} exceeds {maximum} bytes. Select fewer fields, aggregate or slice the result."
        )


class QueryRun:
    """A single execution with a fixed clock, independent read budget and no persistent guest state."""

    def __init__(self, backend, catalog):
        self.backend, self.catalog = backend, catalog
        self.now = datetime.now(LOCAL_TZ)
        self.deadline = time.monotonic() + 20
        self.reads = []
        self.count = 0

    def charge(self):
        if self.count >= MAX_CALLS or time.monotonic() >= self.deadline:
            raise ValueError("Read budget exhausted. Narrow the time window or split the query.")
        self.count += 1

    def read_page(self, name, args):
        self.charge()
        try:
            with closing(connect_read_only(self.backend.paths[name])) as db:
                db.execute("BEGIN")
                page = SOURCES[name].search(db, args)
        except (sqlite3.Error, OSError) as e:
            raise ValueError(f"Cannot read {name}. Check status() and the local schema.") from e
        _bounded_json(page, 512 * 1024, "Source page")
        return page

    def read(self, name, args):
        _bounded_json(args, MAX_INPUT, "Arguments")
        allowed = self.catalog[name]["parameters"]
        unknown = sorted(set(args) - set(allowed))
        if unknown:
            raise ValueError(f"Unknown argument {unknown[0]} for {name}. Check discover().")
        if "date" in args:
            if "since" in args or "until" in args:
                raise ValueError("Use date or since/until")
            start, end = day_range(args.pop("date"))
            args.update(since=start.isoformat(), until=end.isoformat())
        pages = int_arg(args, "pages", 1, 1, 8)
        args.pop("pages", None)
        combined = None
        trace = {"function": name, "calls": 0}
        self.reads.append(trace)
        for _ in range(pages):
            data = self.read_page(name, args)
            trace["calls"] += 1
            page = data.get("page", {})
            if combined is None:
                combined = data
            else:
                combined["items"].extend(data["items"])
                combined["page"] = dict(page, returned=len(combined["items"]))
                if "window" in data:
                    combined["window"]["until"] = data["window"]["until"]
                    known = {p["place"] for p in combined.get("places", [])}
                    combined.setdefault("places", []).extend(
                        p for p in data.get("places", []) if p["place"] not in known
                    )
            if not page.get("has_more") or page.get("next_cursor") is None:
                break
            args["cursor"] = page["next_cursor"]
        trace.update(rows=len(combined["items"]), has_more=bool(page.get("has_more")))
        return combined

    def binding(self, name):
        def call(**kwargs):
            return self.read(name, kwargs)

        return call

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
        _bounded_json([message_ids, kwargs], MAX_INPUT, "Arguments")
        with closing(connect_read_only(self.backend.paths["messages"])) as db:
            db.execute("BEGIN")
            value = messages.contexts(db, message_ids, **kwargs)
        _bounded_json(value, 512 * 1024, "Context page")
        self.reads.append(
            {"function": "contexts", "rows": len(value["items"]), "missing": len(value["missing"])}
        )
        return value

    def overview(self, date=None, sources=None):
        self.charge()
        value = timeline(
            self.backend.paths, self.now.date().isoformat() if date is None else date, sources, self.now
        )
        self.reads.append(
            {
                "function": "timeline",
                "rows": len(value["items"]),
                "coverage": {k: v["status"] for k, v in value["coverage"].items()},
            }
        )
        return value

    def execute(self, code):
        import pydantic_monty as monty

        exports = {name: self.binding(name) for name in SOURCES if name in self.catalog}
        helpers = {
            "timeline": self.overview,
            "around": around,
            "contexts": self.contexts,
            "status": self.status,
        }
        exports.update({k: v for k, v in helpers.items() if k in self.catalog})
        inputs = {
            "today": self.now.date().isoformat(),
            "yesterday": (self.now.date() - timedelta(days=1)).isoformat(),
        }
        try:
            with monty.Monty(max_processes=1, request_timeout=5) as pool:
                with pool.checkout(
                    limits=LIMITS, os_policy={"datetime": self.now, "sleep": "zero"}
                ) as session:
                    value = session.feed_run(
                        code, inputs=inputs, external_lookup=exports, print_callback=lambda *_: None
                    )
        except monty.MontyRuntimeError as exc:
            frames = exc.traceback()
            line = f"line {frames[-1].line}: " if frames else ""
            if str(exc).startswith("NameError:"):
                raise ValueError(
                    line + clip(str(exc), 200) + ". Check discover() for available functions on this node."
                ) from None
            raise ValueError(line + clip(str(exc), 350)) from None
        except monty.MontyError as exc:
            raise ValueError(clip(str(exc), 350)) from None
        if value is None:
            raise ValueError("No result. End with a JSON expression, e.g. rows[:5]. print() is discarded.")
        _bounded_json(value, MAX_RESULT, "Result")
        return {"result": value, "reads": self.reads, "as_of": self.now.isoformat(timespec="seconds")}


class CodeMode:
    def __init__(self, directory: Path):
        root = Path(directory).expanduser().resolve(strict=True)
        if not root.is_dir():
            raise ValueError("Expected a directory of LifeDB indexes")
        self.paths = {name: root / s.filename for name, s in SOURCES.items()}

    def available(self):
        return [n for n, p in self.paths.items() if p.is_file() and not p.is_symlink()]

    def discover(self, query=""):
        if not isinstance(query, str) or len(query) > 100:
            raise ValueError("Expected a short topic or function name")
        names = self.available()
        q = query.strip().casefold()
        if q in ("sources", "来源"):
            return {
                "sources": {
                    n: {"clock": s.clock, "available": n in names, "timeline": bool(s.hourly)}
                    for n, s in SOURCES.items()
                }
            }
        catalog = functions(names)
        if q in catalog:
            return {"details": {q: catalog[q]}}
        return {
            "functions": {
                k: v["description"]
                for k, v in catalog.items()
                if q in (k + " " + v["description"]).casefold()
            },
            "unavailable": [k for k in SOURCES if k not in names],
            "usage": "Call discover with a function name. Use keyword arguments. today/yesterday use UTC+8. [since,until). Last expression is JSON. Check reads for more pages.",
        }

    def execute(self, code):
        if not isinstance(code, str) or not code.strip() or len(code) > MAX_CODE:
            raise ValueError(f"Expected a program of 1..{MAX_CODE} characters")
        return QueryRun(self, functions(self.available())).execute(code)
