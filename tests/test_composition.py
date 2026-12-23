"""Two separate data roots. The coordinator can only see the other root through stdio."""

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from lifedb import demo
from lifedb.code import CodeMode
from lifedb.federation import Hub, announce, manifest, respond
from lifedb.registry import Registry

JOIN = """hit = messages(part="sender_text", keyword=params["word"], fields=["id","sent_at"])["items"][0]
who = select("talk", ["sender_id"], where=[["id","=",hit["id"]]])["items"][0]
day = hit["sent_at"][:10]
photos = select("photos", [], where=[["day","=",day]], count=True)
[who["sender_id"], day, photos["items"][0]["count"]]"""


class Composition(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.here = root / "here"
        demo.create(self.here)
        there = root / "there"
        there.mkdir()
        with closing(sqlite3.connect(there / "album.sqlite")) as db, db:
            db.executescript("""
              CREATE TABLE photos(day TEXT, image BLOB);
              INSERT INTO photos VALUES('2026-04-08',zeroblob(1000000)),
                ('2026-04-08',NULL), ('2026-04-09',NULL);
            """)
        self.remote = Registry(there / "fields.sqlite", there)
        self.remote.register("photos", "album.sqlite", "photos", ["day"], "Local capture date")
        self.base = [sys.executable, "-B", "-m", "lifedb"]
        self.command = self.base + ["--data", str(there), "--registry", str(self.remote.path), "serve-table"]
        self.config = root / "hub"
        self.config.mkdir()
        self.routes = self.config / "routes.json"
        self.routes.write_text(json.dumps({"desk": self.command}))
        self.hub = Hub(self.config)
        self.publish = root / "send.json"
        self.publish.write_text(
            json.dumps(
                {
                    "command": self.base + ["--hub", str(self.config), "receive", "desk"],
                    "clocks": {"photos": "day"},
                }
            )
        )
        self.hub.receive("desk", json.dumps(manifest(self.remote, {"photos": "day"})).encode())
        self.catalog = Registry(self.here / "fields.sqlite", self.here, hub=self.hub)
        self.catalog.register("talk", "messages.sqlite", "messages", ["id", "sender_id"], "Participants")
        self.client = CodeMode(self.here, registry=self.catalog, readers="messages")

    def test_native_local_and_mounted_share_one_execution(self):
        sources = self.client.discover("sources")["sources"]
        self.assertEqual(set(sources), {"messages", "talk", "photos"})
        self.assertEqual(sources["photos"]["fields"], {"day": "TEXT"})
        self.assertTrue(sources["photos"]["mounted"])
        self.assertNotIn(str(self.remote.path), json.dumps(sources))
        self.assertIn("fields", self.client.discover("messages")["details"]["messages"]["parameters"])
        local_album = self.here / "album.sqlite"
        original = local_album.read_bytes()
        data = self.client.execute(JOIN.replace('params["word"]', '"看鸟"'))
        self.assertEqual(data["result"], ["阿禾", demo.DAY, 2])
        self.assertEqual([r["function"] for r in data["reads"]], ["messages", "select", "select"])
        self.assertEqual(
            data["reads"][-1],
            dict(function="select", source="photos", rows=1, mounted=True, node="desk", has_more=False),
        )
        self.assertEqual(local_album.read_bytes(), original)

    def test_move_a_table_without_editing_the_saved_program(self):
        self.catalog.save("day", JOIN, {"word": "看鸟"}, "Count by date", run=self.client.new_run())
        call = 'api_day(word="看鸟")'
        mounted = self.client.execute(call)
        local = Registry(self.catalog.path, self.here)
        with closing(sqlite3.connect(self.here / "dates.sqlite")) as db, db:
            db.executescript("""
                CREATE TABLE captures(day TEXT);
                INSERT INTO captures VALUES ('2026-04-08'),('2026-04-08');
            """)
        local.register("photos", "dates.sqlite", "captures", ["day"], "Local capture date")
        here = CodeMode(self.here, registry=local, readers="messages").execute(call)
        self.assertEqual(here["result"], mounted["result"])
        self.assertTrue(mounted["reads"][-1]["mounted"])
        self.assertNotIn("mounted", here["reads"][-1])

    def test_mixed_saved_function_through_cli(self):
        script = self.here / "by_day.monty"
        script.write_text(JOIN, encoding="utf-8")
        args = self.base + [
            "--data",
            str(self.here),
            "--registry",
            str(self.catalog.path),
            "--hub",
            str(self.config),
            "--readers",
            "messages",
        ]
        subprocess.check_output(
            args
            + [
                "save-query",
                "by_day",
                "--script",
                str(script),
                "--example",
                '{"word":"看鸟"}',
                "--description",
                "Photos on date of first match",
            ]
        )
        response = json.loads(subprocess.check_output(args + ["execute", 'api_by_day(word="望远镜")']))
        self.assertEqual(response["result"], ["阿禾", demo.DAY, 2])
        locked = CodeMode(self.here, registry=self.catalog)
        self.assertEqual(set(locked.discover()["functions"]), {"select", "around"})
        with self.assertRaises(ValueError):
            locked.execute('api_by_day(word="望远镜")')
        self.assertIn("api_by_day", self.client.discover()["functions"])

    def test_projections_and_count_pages(self):
        page = self.client.execute('messages(limit=1, fields=["id","sender"], compact=True)')["result"]
        self.assertEqual(page["columns"], ["id", "sender"])
        self.assertEqual(len(page["rows"][0]), 2)
        self.assertTrue(page["page"]["has_more"])
        q = 'select("photos",["day"], count=True,order_by=["-count","day"],compact=True,limit=1,offset={})'
        remote_only = CodeMode(self.here, registry=Registry(None, self.here, hub=self.hub))
        page = remote_only.execute(q.format(0))["result"]
        self.assertEqual(
            page,
            dict(columns=["day", "count"], rows=[[demo.DAY, 2]], page=dict(has_more=True, next_offset=1)),
        )
        self.assertEqual(remote_only.execute(q.format(1))["result"]["rows"], [["2026-04-09", 1]])
        self.assertEqual(
            remote_only.execute('select("photos", [],count=True,where=[["day","=","never"]])')["result"][
                "items"
            ],
            [{"count": 0}],
        )
        for q in (
            'select("photos",["image"])',
            'select("photos",[],count=True,where=[["image","is",None]])',
            'select("photos",["day"],order_by=["image"])',
            'select("photos",["day"],count=True,order_by=["image"])',
            "messages(fields=[])",
            'messages(fields=["id","id"])',
        ):
            with self.subTest(q=q), self.assertRaises(ValueError):
                self.client.execute(q)

    def test_narrow_reader_grant_also_applies_inside_saved_queries(self):
        self.assertEqual(
            self.client.discover("timeline")["details"]["timeline"]["parameters"]["sources"], ["messages"]
        )
        for code in ('timeline(sources=["phone"])', "status()", "browsing()", 'select("talk",["sent_at"])'):
            with self.subTest(code=code), self.assertRaises(ValueError):
                self.client.execute(code)
        self.catalog.save(
            "hours", 'timeline(date="2026-04-08")["coverage"]', {}, "Hours", run=self.client.new_run()
        )
        wider = CodeMode(self.here, registry=self.catalog, readers=["messages", "phone"])
        self.assertEqual(set(wider.execute("api_hours()")["result"]), {"messages"})
        with self.assertRaisesRegex(ValueError, "budget"):
            wider.execute('for i in range(6):\n    api_hours()\n    select("talk",["id"])\n1')

    def test_old_catalog_migration_is_explicit_and_keeps_reader_scope_empty(self):
        with closing(sqlite3.connect(self.catalog.path)) as db, db:
            db.execute("ALTER TABLE queries DROP COLUMN readers")
            db.execute(
                "INSERT INTO queries VALUES (?,?,?,?)", ("old", "messages(limit=1)", "{}", "No permission")
            )
        with self.assertRaises(ValueError):
            self.client.execute("api_old()")
        with closing(sqlite3.connect(self.catalog.path)) as db:
            self.assertEqual(len(db.execute("PRAGMA table_info(queries)").fetchall()), 4)
        self.catalog.save("one", "1", {}, "Constant")
        self.assertEqual(self.client.execute("api_one()")["result"], 1)
        with self.assertRaises(ValueError):
            self.client.execute("api_old()")

    def test_no_silent_fallback_when_offline_or_ambiguous(self):
        self.routes.write_text(json.dumps({"desk": [sys.executable, "-c", "raise SystemExit(1)"]}))
        info = self.client.discover("tables")["tables"]["photos"]
        self.assertFalse(info["available"])
        self.assertEqual(info["fields"], {"day": "TEXT"})
        self.assertEqual(info["range"], {"field": "day", "from": demo.DAY, "to": "2026-04-09"})
        self.assertEqual(
            self.client.execute('select("talk", [], count=True)')["result"]["items"], [{"count": 4}]
        )
        with self.assertRaisesRegex(ValueError, "photos failed"):
            CodeMode(self.here, registry=self.catalog, readers="photos").execute(
                'select("photos",[],count=True)'
            )
        self.routes.write_text(json.dumps({"desk": self.command}))
        self.assertTrue(self.client.discover("tables")["tables"]["photos"]["available"])
        local = Registry(self.catalog.path, self.here)
        local.register("photos", "messages.sqlite", "messages", ["id"], "Collision")
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            self.catalog.snapshot()

    def test_live_announcement_and_withdrawal(self):
        # The same running coordinator picks up changes without a restart.
        args = self.command[:-1] + ["--announce-to", str(self.publish)]
        self.assertEqual(json.loads(subprocess.check_output(args + ["announce"])), {"accepted": 1})
        subprocess.check_output(
            args
            + [
                "register-source",
                "dates",
                "--file",
                "album.sqlite",
                "--table",
                "photos",
                "--fields",
                "day",
                "--description",
                "Capture dates",
            ]
        )
        self.assertIn("dates", self.client.discover("tables")["tables"])
        self.assertEqual(
            self.client.execute('select("dates",[],count=True)')["result"]["items"], [{"count": 3}]
        )
        subprocess.check_output(args + ["unregister-source", "dates"])
        with self.assertRaisesRegex(ValueError, "Unknown registered source"):
            self.client.execute('select("dates",["day"])')
        self.assertTrue((self.remote.root / "album.sqlite").is_file())
        self.remote.unregister("photos")
        self.assertFalse(self.client.discover("tables")["tables"]["photos"]["available"])
        with self.assertRaises(ValueError):
            self.client.execute('select("photos",["day"])')
        self.assertEqual(announce(self.remote, self.publish), {"accepted": 0})
        self.assertNotIn("photos", self.client.discover("tables")["tables"])

    def test_registration_identity_is_fixed_and_all_or_nothing(self):
        self.routes.write_text(json.dumps({"desk": self.command, "other": self.command}))
        data = manifest(self.remote, {})
        self.hub.receive("other", json.dumps({"old": data["photos"]}).encode())
        with self.assertRaises(sqlite3.IntegrityError):
            self.hub.receive("other", json.dumps({"new": data["photos"], **data}).encode())
        self.assertEqual(set(self.catalog.snapshot().remote), {"old", "photos"})
        for payload in [
            {"photos": dict(data["photos"], command=["x"])},
            {"photos": dict(data["photos"], node="other")},
            {"bad.path": data["photos"]},
        ]:
            with self.assertRaises(ValueError):
                self.hub.receive("desk", json.dumps(payload).encode())
        with self.assertRaises(ValueError):
            self.hub.receive("untrusted", b"{}")
        self.assertEqual(set(self.catalog.snapshot().remote), {"old", "photos"})
        self.routes.write_text("{}")
        self.assertEqual(self.catalog.snapshot().remote, {})

    def test_announcements_exclude_data_and_local_configuration(self):
        self.remote.save("secret_api", "42", {}, "Private script")
        payload = manifest(self.remote, {})
        self.assertEqual(
            payload, {"photos": {"description": "Local capture date", "fields": {"day": "TEXT"}}}
        )
        with self.assertRaises(ValueError):
            manifest(self.remote, {"photos": "image"})
        self.remote.register("photos", "album.sqlite", "photos", ["day", "image"], "Wider", replace=True)
        with self.assertRaises(ValueError):
            self.client.execute('select("photos",["day"])')

    def test_host_config_and_endpoint_reject_programs(self):
        self.routes.write_text('{"desk":"run me"}')
        with self.assertRaises(ValueError):
            self.hub.channels()
        for request in (
            dict(op="execute", code="1"),
            dict(op="describe", table="other"),
            dict(op="describe", code="1"),
            dict(op="select", fields=["day"], options={"sql": "1"}),
        ):
            payload = json.dumps({"table": "photos", **request}).encode()
            with self.assertRaises(ValueError):
                respond(self.remote, payload)
        self.assertIn("error", json.loads(subprocess.check_output(self.command, input=b"invalid")))
