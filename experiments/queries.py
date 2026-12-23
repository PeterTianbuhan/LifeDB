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


ALL = (
    "SELECT sender_id,id,sender_text FROM messages "
    "WHERE instr(coalesce(sender_text,'')||coalesce(quoted,'')||coalesce(forwarded,'')||"
    "coalesce(unattributed,''),?) ORDER BY sent_at DESC,id DESC LIMIT -1 OFFSET ?"
)
OWN = "SELECT sender_id,id,sender_text FROM messages WHERE instr(sender_text,?) ORDER BY sent_at DESC,id DESC LIMIT -1 OFFSET ?"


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
        offset = 0
        while True:
            page = ask(f"sql({ALL!r},['看鸟',{offset}])")
            for m in page["items"]:
                if "看鸟" in (m["sender_text"] or ""):
                    result.setdefault(m["sender_id"], m["id"])
            if not page["page"]["has_more"]:
                break
            offset += len(page["items"])
    else:
        statement = OWN if mode == "source" else ALL
        result = ask(f"""out={{}}
for offset in range(0,400,50):
    p=sql({statement!r},["看鸟",offset])
    for m in p["items"]:
        if "看鸟" in (m["sender_text"] or ""):
            out.setdefault(m["sender_id"],m["id"])
    if not p["page"]["has_more"]:
        break
if p["page"]["has_more"]:
    raise ValueError("incomplete query")
out""")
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
