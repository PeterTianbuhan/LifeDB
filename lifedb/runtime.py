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
            "hint": "No available match on this node. Check unavailable and status().",
        }
    answer["details"] = {name: catalog[name] for name in matched[:3]}
    if len(matched) > 3:
        answer["also_matched"] = matched[3:]
    return answer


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

    def exports(self):
        """Only these bindings are visible to the guest."""
        raise NotImplementedError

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
        value = self.evaluate(code, self.exports())
        result = self.present(value)
        bounded_json(result["result"] if result.keys() == {"result"} else result, MAX_RESULT, "Result")
        return {**result, "reads": self.reads, "as_of": self.now.isoformat(timespec="seconds")}
