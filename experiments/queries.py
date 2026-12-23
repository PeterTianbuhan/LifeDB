"""Same evidence and answer, three ways to choose what crosses the tool boundary."""

import json
import tempfile
from pathlib import Path
from statistics import median
from time import perf_counter

from lifedb import CodeMode
from lifedb.mcp_common import json_text
from lifedb.sources.messages import load


def lines(n):
    for i in range(n):
        phrase = "下次想看鸟叫我。"
        parts = [
            dict(sender_text=phrase),
            dict(sender_text="我也去", quoted=phrase),
            dict(forwarded=phrase),
            dict(unattributed=phrase),
        ][i % 4]
        yield json.dumps(
            dict(
                id=f"msg-{i:06d}",
                sent_at=f"2026-04-08T08:{i // 60:02d}:{i % 60:02d}+08:00",
                platform="example",
                chat_id="walk",
                sender_id=f"u{i % 7}",
                sender=f"同学{i % 7}",
                **parts,
            )
        )


REDUCE = """
if p['page']['has_more']:
    raise ValueError("incomplete query")
out={}
for m in p["items"]:
    if "看鸟" in m.get("sender_text",""):
        out.setdefault(m['sender_id'],m['id'])
out"""


def trial(db, mode):
    requests = reads = amount = 0

    def ask(code):
        nonlocal requests, reads, amount
        reply = db.execute(code)
        requests += 1
        reads += sum(r.get("calls", 1) for r in reply["reads"])
        amount += len(json_text(reply).encode("utf8"))
        return reply["result"]

    started = perf_counter()
    if mode == "pages":
        result = {}
        cursor = None
        while True:
            page = ask(f"messages(keyword='看鸟',limit=50,cursor={cursor!r})")
            for m in page["items"]:
                if "看鸟" in m.get("sender_text", ""):
                    result.setdefault(m["sender_id"], m["id"])
            if not page["page"]["has_more"]:
                break
            cursor = page["page"]["next_cursor"]
    else:
        arg = ',part="sender_text"' if mode == "source" else ""
        result = ask(f"""p=messages(keyword="看鸟",limit=50,pages=8{arg})""" + REDUCE)
    return result, (requests, reads, amount, (perf_counter() - started) * 1000)


def run(n=120, repeats=5):
    with tempfile.TemporaryDirectory() as tmp:
        load(Path(tmp) / "messages.sqlite", lines(n))
        db = CodeMode(tmp)
        expected = {f"u{i % 7}": f"msg-{i:06d}" for i in range(0, n, 4)}
        stats = {}
        for mode in ("pages", "program", "source"):
            runs = []
            for _ in range(repeats):
                answer, metrics = trial(db, mode)
                if answer != expected:
                    raise AssertionError((mode, answer, expected))
                runs.append(metrics)
            stats[mode] = dict(
                zip(
                    ("requests", "page_reads", "reply_bytes", "local_ms"),
                    [round(median(v), 2) for v in zip(*runs)],
                )
            )
        return stats


if __name__ == "__main__":
    for n in (12, 120, 400):
        print(n, run(n))
