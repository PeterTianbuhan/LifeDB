"""One request, one interpreter. Hosts explicitly supply the query functions and storage."""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta

from .mcp_common import LOCAL_TZ, clip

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


class QueryRun:
    """A single execution with a fixed clock, independent read budget and no persistent guest state."""

    def __init__(self):
        self.now = datetime.now(LOCAL_TZ)
        self.deadline = time.monotonic() + 20
        self.reads = []
        self.count = 0

    def charge(self):
        if self.count >= MAX_CALLS or time.monotonic() >= self.deadline:
            raise ValueError("Read budget exhausted. Narrow the time window or split the query.")
        self.count += 1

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

    def execute(self, code, exports):
        value = self.evaluate(code, exports)
        bounded_json(value, MAX_RESULT, "Result")
        return {"result": value, "reads": self.reads, "as_of": self.now.isoformat(timespec="seconds")}
