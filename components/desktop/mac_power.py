"""A snapshot of Mac sleep transitions. Do not retain the underlying power log."""

import argparse
import re
import subprocess
from datetime import datetime
from pathlib import Path

from lifedb.sources.storage import instant, now, replace_snapshot

SCHEMA = """
CREATE TABLE IF NOT EXISTS power (
  seq INTEGER PRIMARY KEY, at TEXT NOT NULL, event TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS power_at ON power(at);
"""
# "Wake Requests" is a schedule. A background wake does not imply an active user.
TRANSITION = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} [+-]\d{4})\s+"
    r"(Sleep(?=\s+Entering Sleep state\b)|DarkWake(?=\s+DarkWake from\b)|"
    r"Wake(?=\s+(?:Wake from|DarkWake to FullWake)\b))"
)


def events(lines):
    seq = 0
    for line in lines:
        if match := TRANSITION.match(line):
            stamp, event = match.groups()
            seq += 1
            local = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S %z")
            yield seq, instant(local.isoformat()), event.lower()


def collect(directory):
    checked = now()
    with subprocess.Popen(
        ["/usr/bin/pmset", "-g", "log"], stdout=subprocess.PIPE, text=True, encoding="utf-8", errors="replace"
    ) as process:
        rows = list(events(process.stdout))
        if process.wait():
            raise ValueError("Could not read the power log")
    return replace_snapshot(directory / "power.sqlite", SCHEMA, "power", rows, checked)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    print(collect(parser.parse_args().directory))
