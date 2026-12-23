"""One request, one interpreter. Hosts explicitly supply the query functions and storage."""

from __future__ import annotations

import json
import time
from datetime import date, datetime, timedelta

from .mcp_common import LOCAL_TZ, clip, int_arg, normalized_time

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


def day_range(value: str) -> tuple[datetime, datetime]:
    try:
        d = date.fromisoformat(value)
        if d.isoformat() != value:
            raise ValueError
        start = datetime(d.year, d.month, d.day, tzinfo=LOCAL_TZ)
        return start, start + timedelta(days=1)
    except (ValueError, TypeError, OverflowError):
        raise ValueError("date must be YYYY-MM-DD (Asia/Shanghai)") from None


def around(at: str, minutes: int = 10) -> dict:
    if not isinstance(at, str) or len(at) > 64:
        raise ValueError("at must be an ISO timestamp")
    center = datetime.fromisoformat(normalized_time(at))
    offset = timedelta(minutes=int_arg({"minutes": minutes}, "minutes", 10, 1, 1440))
    return {"since": (center - offset).isoformat(), "until": (center + offset).isoformat()}


def bounded_json(value, maximum, label):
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


def discover(query, catalog, *, sources, unavailable, usage, summaries=None, aliases=None):
    """Search only descriptions of capabilities explicitly exposed by the current host."""
    if not isinstance(query, str) or len(query) > 100:
        raise ValueError("Expected a short topic or function name")
    q = query.strip().casefold()
    if q in {"sources", "来源"}:
        return {"sources": sources}
    names = (
        summaries if summaries is not None else {name: info["description"] for name, info in catalog.items()}
    )
    answer = {"unavailable": list(unavailable)} if unavailable else {}
    if not q:
        return {**answer, "functions": names, "usage": usage}
    aliases = aliases or {}
    matched = (
        [q]
        if q in catalog
        else [
            name
            for name, info in catalog.items()
            if q in " ".join((name, aliases.get(name, ""), names[name], info["description"])).casefold()
        ]
    )
    if not matched:
        return {
            **answer,
            "functions": names,
            "hint": "No available match. Check discover(query='sources').",
        }
    answer["details"] = {name: catalog[name] for name in matched[:3]}
    if len(matched) > 3:
        answer["also_matched"] = matched[3:]
    return answer


def reader_scope(registry, readers, known):
    """A field-only catalog never implicitly grants access to neighboring databases."""
    if readers is None:
        return None if registry is None else frozenset()
    if isinstance(readers, str):
        readers = [s.strip() for s in readers.split(",")]
    scope = frozenset(readers)
    if not scope <= set(known):
        raise ValueError("Unknown built-in source. Check the host's source catalog.")
    return scope


def _scoped(names, readers):
    if readers is None:
        return set(names)
    allowed = set(readers) | {"around"}
    if "messages" in readers:
        allowed.add("contexts")
    if readers:
        allowed.add("timeline")
    return set(names) & allowed


def _page_function(name):
    return name not in {"around", "contexts", "status"}


def _project(call):
    """Filter only fields already returned by a trusted reader. Never infer SQL from a display field."""

    def read(*args, **kwargs):
        fields = kwargs.pop("fields", None)
        compact = kwargs.pop("compact", False)
        if fields is None and compact is False:
            return call(*args, **kwargs)
        if type(compact) is not bool:
            raise ValueError("compact must be boolean")
        if fields is not None and (
            not isinstance(fields, list)
            or not 1 <= len(fields) <= 64
            or not all(isinstance(f, str) and 0 < len(f) <= 128 for f in fields)
            or len(fields) != len(set(fields))
        ):
            raise ValueError("fields must name 1..64 different row fields")
        page = call(*args, **kwargs)
        rows = page.get("items") if isinstance(page, dict) else None
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValueError("This view does not return rows")
        if fields is None:
            fields = list(dict.fromkeys(k for row in rows for k in row))
        meta = {k: v for k, v in page.items() if k != "items"}
        if compact:
            return {**meta, "columns": fields, "rows": [[r.get(k) for k in fields] for r in rows]}
        return {**meta, "items": [{k: r[k] for k in fields if k in r} for r in rows]}

    return read


def _limit_timeline(call, allowed):
    def timeline(date=None, sources=None, **kwargs):
        if sources is None:
            sources = sorted(allowed)
        if (
            not isinstance(sources, list)
            or not sources
            or any(not isinstance(k, str) or k not in allowed for k in sources)
        ):
            raise ValueError("Choose timeline sources from this query's permitted readers")
        return call(date=date, sources=sources, **kwargs)

    return timeline


class Access:
    """One capability set for discovery, ad hoc execution and stored calls in this request."""

    def __init__(self, registry=None, readers=None, hourly=()):
        self.snapshot = registry.snapshot() if registry is not None else None
        self.readers = readers
        self.hourly = frozenset(hourly)

    def names(self, names, readers):
        allowed = _scoped(names, readers)
        if readers is not None and not self.hourly.intersection(readers):
            allowed.discard("timeline")
        return allowed

    def discover(self, query, catalog, *, sources, unavailable, usage, summaries=None, aliases=None):
        names = self.names(catalog, self.readers)
        details = {}
        for name, spec in catalog.items():
            if name not in names:
                continue
            params = dict(spec["parameters"])
            if name == "timeline" and self.readers is not None:
                params["sources"] = sorted(self.hourly.intersection(self.readers))
            if _page_function(name):
                params.update(
                    fields="optional list of output fields per item",
                    compact="true for columns and rows instead of items",
                )
            details[name] = {**spec, "parameters": params}
            if name == "timeline" and self.readers is not None:
                details[name]["example"] = "timeline(date=yesterday)"
        if self.readers is not None:
            sources = {k: v for k, v in sources.items() if k in self.readers}
            unavailable = [k for k in unavailable if k in self.readers]
        if self.snapshot is not None:
            if isinstance(query, str) and query.strip().casefold() in ("tables", "表", "sources", "来源"):
                tables = self.snapshot.describe()
                if query.strip().casefold() in ("tables", "表"):
                    return {"tables": tables}
                sources = dict(sources)
                for name, info in tables.items():
                    if name in sources:
                        sources[name] = {**sources[name], "table": info}
                    else:
                        sources[name] = {**info, "via": "select"}
            extra = self.snapshot.functions(self.readers)
            if (set(extra) & set(details)) - {"around"}:
                raise ValueError("Conflicting query names")
            details = {**extra, **details}
            usage = (
                "Use discover('tables') for select columns and availability. Check page.has_more. "
                "Filters on mounted tables go to their hosts. 16 reads, 24 KiB result. "
                "today/yesterday use UTC+8. Check each table's clock."
            )
        labels = {k: (summaries or {}).get(k, v["description"]) for k, v in details.items()}
        return discover(
            query,
            details,
            sources=sources,
            unavailable=unavailable,
            usage=usage,
            summaries=labels,
            aliases=aliases,
        )

    def native(self, run, readers):
        exports = run.exports()
        names = self.names(exports, readers)
        allowed = {}
        for name, call in exports.items():
            if name not in names:
                continue
            if name == "timeline" and readers is not None:
                call = _limit_timeline(call, self.hourly.intersection(readers))
            allowed[name] = _project(call) if _page_function(name) else call
        return allowed

    def bindings(self, run):
        allowed = self.native(run, self.readers)
        if self.snapshot is not None:
            extra = self.snapshot.bindings(run, self.readers)
            if set(extra) & set(allowed):
                raise ValueError("Conflicting query names")
            allowed.update(extra)
        return allowed


class QueryRun:
    """A single execution with a fixed clock, independent read budget and no persistent guest state."""

    def __init__(self, backend, catalog, *, access=None):
        self.access = access or Access()
        self.backend, self.catalog = backend, catalog
        self.now = datetime.now(LOCAL_TZ)
        self.deadline = time.monotonic() + 20
        self.reads = []
        self.count = 0

    def charge(self):
        if self.count >= MAX_CALLS or time.monotonic() >= self.deadline:
            raise ValueError("Read budget exhausted. Narrow the time window or split the query.")
        self.count += 1

    def exports(self):
        """Only these bindings are visible to the guest."""
        return {"around": around}

    def read_page(self, name, args):
        """Return the next page as a plain dict. The host owns all I/O and authorization."""
        raise NotImplementedError

    def read(self, name, args):
        return self.fetch(name, args, self.catalog[name]["parameters"])

    def fetch(self, name, args, parameters):
        """Apply common arguments, account for every page and keep a single read trace."""
        bounded_json(args, MAX_INPUT, "Arguments")
        if "date" in args and "since" in parameters and "until" in parameters:
            if "since" in args or "until" in args:
                raise ValueError("Use date or since/until, not both.")
            start, end = day_range(args.pop("date"))
            args.update(since=start.isoformat(), until=end.isoformat())
        pages = 1
        if "cursor" in parameters:
            pages = int_arg(args, "pages", 1, 1, 8)
            args.pop("pages", None)
        unknown = sorted(set(args) - set(parameters))
        if unknown:
            raise ValueError(f"Unknown argument {unknown[0]} for {name}. Use discover(query='{name}').")
        combined = None
        trace = {"function": name, "calls": 0}
        self.reads.append(trace)
        for _ in range(pages):
            self.charge()
            trace["calls"] += 1
            try:
                data = self.read_page(name, args)
            except ValueError:
                trace["error"] = True
                raise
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
        if "items" in combined:
            trace.update(rows=len(combined["items"]), has_more=bool(page.get("has_more")))
        return combined

    def binding(self, name):
        def call(**kwargs):
            return self.read(name, kwargs)

        return call

    def present(self, value):
        """A host may format a direct page after the guest finishes computing."""
        if isinstance(value, dict) and "coverage" in value:
            for read in self.reads:
                if read.get("coverage") == value["coverage"]:
                    read.pop("coverage", None)
        return {"result": value}

    def evaluate(self, code, exports, *, params=None):
        if not isinstance(code, str) or not code.strip() or len(code) > MAX_CODE:
            raise ValueError(f"Expected a program of 1..{MAX_CODE} characters")
        try:
            import pydantic_monty as monty
        except ImportError:
            raise ValueError(
                "Install pydantic-monty in the query environment. Host Python execution is disabled."
            ) from None
        inputs = {
            "today": self.now.date().isoformat(),
            "yesterday": (self.now.date() - timedelta(days=1)).isoformat(),
        }
        if params is not None:
            inputs["params"] = params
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
        return value

    def execute(self, code):
        value = self.evaluate(code, self.access.bindings(self))
        result = self.present(value)
        bounded_json(result["result"] if result.keys() == {"result"} else result, MAX_RESULT, "Result")
        return {**result, "reads": self.reads, "as_of": self.now.isoformat(timespec="seconds")}
