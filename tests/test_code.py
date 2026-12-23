"""Code Mode works with just a directory of independent SQLite indexes."""

import json
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from components.desktop import chat_export, dialogs
from experiments.queries import run
from lifedb import CodeMode, demo
from lifedb.catalog import SOURCES
from lifedb.collectors import git_history
from lifedb.sources import messages
from lifedb.stdio import handle


class LocalTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = CodeMode(self.root)

    def ask(self, code):
        return self.db.execute(code)["result"]

    def test_missing_and_broken_indexes(self):
        self.assertNotIn("contexts", self.db.discover()["functions"])
        self.assertEqual(self.ask("timeline()")["items"], [])
        self.assertEqual(list(self.root.iterdir()), [])
        (self.root / "messages.sqlite").write_bytes(b"not a database")
        (self.root / "album.sqlite").symlink_to(self.root / "messages.sqlite")
        status = self.ask("status()")["datasets"]
        self.assertEqual(status["messages"]["status"], "unreadable")
        self.assertEqual(status["photos"]["status"], "missing")
        self.assertEqual(self.ask("timeline()")["coverage"]["messages"]["status"], "unreadable")
        with self.assertRaises(ValueError):
            demo.create(self.root)

    def test_independent_sources(self):
        demo.create(self.root)
        old = {p: p.read_bytes() for p in self.root.iterdir()}
        self.assertEqual(set(self.db.discover("sources")["sources"]), set(SOURCES))
        for name, info in self.ask("status()")["datasets"].items():
            with self.subTest(source=name):
                self.assertEqual(info["status"], "ok")
                self.assertGreater(info["rows"], 0)
                self.assertTrue(self.ask(f"{name}(date='{demo.DAY}')")["items"])
                help = self.db.discover(name)["details"][name]
                self.ask(help["example"])
        daily = self.ask(f"timeline(date='{demo.DAY}')")
        self.assertEqual(set(daily["coverage"]), set(SOURCES))
        self.assertEqual({x["status"] for x in daily["coverage"].values()}, {"ok"})
        self.assertEqual({p: p.read_bytes() for p in self.root.iterdir()}, old)

    def test_phone_windows_merge_and_other_readers_ignore_similar_metadata(self):
        demo.create(self.root)
        page = self.ask(f"phone(date='{demo.DAY}', limit=4, pages=3)")
        same = self.ask(f"phone(date='{demo.DAY}', limit=12)")
        self.assertEqual(page, same)
        self.assertEqual(page["items"][0]["speech_lines"], 1)
        self.assertTrue(page["window"]["until"].startswith(demo.DAY + "T12:"))

        # A different reader can use "window" without adopting the phone's place format.
        run = self.db.new_run()
        pages = iter(
            [
                {"window": "one", "items": [1], "page": {"has_more": True, "next_cursor": 1}},
                {"window": "two", "items": [2], "page": {"has_more": False}},
            ]
        )
        run.read_page = lambda name, args: next(pages)
        result = run.fetch("example", {"pages": 2}, {"cursor": {}})
        self.assertEqual(result["items"], [1, 2])
        self.assertEqual(result["window"], "one")
        self.assertNotIn("places", result)

    def test_attribution_context_and_join(self):
        demo.create(self.root)
        hits = self.ask("messages(keyword='看鸟')['items']")
        self.assertEqual([m["id"] for m in hits], ["m4", "m2", "m1"])
        self.assertIn("forwarded", hits[0])
        self.assertIn("quoted", hits[1])
        self.assertEqual(self.ask(demo.QUERY), [["阿禾", hits[-1]["sender_text"], ["白鹭和苍鹭怎么分"]]])
        context = self.ask("contexts(['m2','m1','m2','missing'])")
        self.assertEqual(context["windows"]["m2"], ["m1", "m2", "m3"])
        self.assertEqual(len(context["items"]), 3)
        self.assertEqual(context["missing"], ["missing"])

    def test_equal_timestamps_cursor_and_boundaries(self):
        record = dict(
            platform="test",
            sent_at="2026-04-08T00:01:00Z",
            chat_id="c",
            sender_id="s",
            sender="S",
            sender_text="rain",
        )

        def line(i):
            return json.dumps(dict(id=i, **record))

        path = self.root / "messages.sqlite"
        messages.load(path, map(line, "abc"))
        with self.assertRaises(sqlite3.IntegrityError):
            messages.load(path, map(line, "dd"))
        hits = self.ask("messages(limit=1,pages=3,since='2026-04-08T08:01:00+08:00')")
        self.assertEqual([m["id"] for m in hits["items"]], ["c", "b", "a"])
        self.assertFalse(hits["page"]["has_more"])
        self.assertEqual(self.ask("messages(until='2026-04-08T08:01:00+08:00')")["items"], [])
        cursor = self.ask("messages(limit=1)['page']['next_cursor']")
        with self.assertRaisesRegex(ValueError, "[Cc]ursor"):
            self.ask(f"messages(keyword='rain',cursor={cursor!r})")

    def test_budget_and_isolation(self):
        for code in (
            "[status() for i in range(17)]",
            "open('any_path')",
            "unknown_tool()",
            "'a'*25000",
            "print(42)",
        ):
            with self.subTest(code=code), self.assertRaises(ValueError):
                self.ask(code)
        self.assertEqual(self.ask("x = 1\nx"), 1)
        with self.assertRaises(ValueError):
            self.ask("x")

    def test_stdio_contract(self):
        def send(method, **params):
            return handle(self.db, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})["result"]

        self.assertEqual(send("initialize", protocolVersion="2025-06-18")["protocolVersion"], "2025-06-18")
        self.assertEqual([t["name"] for t in send("tools/list")["tools"]], ["discover", "execute"])
        self.assertTrue(send("tools/call", name="execute", arguments={"code": "messages()"})["isError"])
        data = send("tools/call", name="execute", arguments={"code": "2+3"})
        self.assertEqual(json.loads(data["content"][0]["text"])["result"], 5)

    def test_git_snapshot(self):
        project = self.root / "project"
        project.mkdir()

        def git(*args):
            subprocess.run(["git", "-C", str(project), *args], check=True, capture_output=True)

        git("init", "-q")
        git("config", "user.email", "person@example.org")
        git("config", "user.name", "Test")
        git("-c", "core.hooksPath=/dev/null", "commit", "--no-gpg-sign", "--allow-empty", "-m", "a change")
        for alias in ("one", "two", "two"):
            git_history.import_local(self.root, project, alias)
        rows = self.ask("commits(mine=True)")["items"]
        self.assertEqual(sorted(r["repo"] for r in rows), ["one", "two"])

    def test_dialogs(self):
        path = self.root / "dialog.jsonl"
        event = dict(
            type="response_item",
            timestamp="2026-04-08T04:00:00Z",
            payload=dict(type="message", role="user", content="如何查昨天的记录？"),
        )
        path.write_text(json.dumps(event) + "\n", encoding="utf-8")
        for _ in range(2):
            dialogs.collect(self.root, "codex", [path])
        (tagged,) = dialogs.parse_file(path, "codex", {}, device="desk")
        self.assertEqual(tagged[1], "desk")
        hits = self.ask("agents(date='2026-04-08',role='user')")["items"]
        self.assertEqual([m["text"] for m in hits], [event["payload"]["content"]])

    def test_chat_export(self):
        source = self.root / "old.sqlite"
        with closing(sqlite3.connect(source)) as db, db:
            db.execute(
                "CREATE TABLE messages(id,platform,conversation_id,sender_id,sender_name,sent_at,message_kind,content_json)"
            )
            db.execute(
                "INSERT INTO messages VALUES('m','demo','group','x','X',?,'quote',?)",
                (
                    demo.at("10:00"),
                    json.dumps(dict(fields=dict(title=["yes"], content=["go?"], displayname=["Y"]))),
                ),
            )
        messages.load(self.root / "messages.sqlite", chat_export.export(source))
        self.assertFalse(self.ask("messages(keyword='go?',part='sender_text')")["items"])
        item = self.ask("messages(keyword='go?',part='quoted')")["items"][0]
        self.assertEqual((item["sender_text"], item["quoted_sender"]), ("yes", "Y"))

    def test_query_strategies(self):
        stats = run(120, 1)
        self.assertEqual([s["requests"] for s in stats.values()], [3, 1, 1])
        self.assertEqual([s["page_reads"] for s in stats.values()], [3, 3, 1])


if __name__ == "__main__":
    unittest.main()
