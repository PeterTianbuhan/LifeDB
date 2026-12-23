import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from experiments.registered import run
from lifedb import CodeMode
from lifedb.mcp_common import connect_read_only
from lifedb.registry import Registry
from lifedb.stdio import handle


class RegistryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "fieldnotes.sqlite"
        with closing(sqlite3.connect(self.source)) as db, db:
            db.executescript("""
              CREATE TABLE visits(id TEXT PRIMARY KEY, place TEXT, birds INTEGER, secret TEXT);
              INSERT INTO visits VALUES ('a','lake',4,'private'), ('b','forest',1,'private'),('c','lake',2,'private');
            """)
        self.registry = Registry(self.root / "catalog.sqlite", self.root)
        self.client = CodeMode(self.root, registry=self.registry)
        self.registry.register(
            "walk", "fieldnotes.sqlite", "visits", ["id", "place", "birds"], "Bird sightings"
        )
        self.body = """select("walk",["id"],where=[["place","=",params["place"]]],order_by=["-birds","id"])["items"]"""

    def test_only_registered_tables_need_no_builtins(self):
        # Copy only the query engine. The optional catalog, readers and collectors are absent.
        package = self.root / "lifedb"
        package.mkdir()
        src = Path(__file__).resolve().parents[1] / "lifedb"
        for name in ("__init__", "code", "access", "registry", "runtime", "mcp_common"):
            shutil.copyfile(src / f"{name}.py", package / f"{name}.py")
        subprocess.run(
            [
                sys.executable,
                "-IB",
                "-c",
                """
import sys
from pathlib import Path
root = Path.cwd()
sys.path.insert(0, str(root))
from lifedb import CodeMode
from lifedb.registry import Registry
reg = Registry(root / "catalog.sqlite", root)
db = CodeMode(root, registry=reg)
assert set(db.discover()["functions"]) == {"around", "select"}
reg.save("birds", 'select("walk", ["birds"], order_by=["id"])["items"]', {}, "Birds", run=db.new_run())
assert db.execute("api_birds()")["result"] == [{"birds": 4}, {"birds": 1}, {"birds": 2}]
assert set(db.discover("sources")["sources"]) == {"walk"}
""",
            ],
            cwd=self.root,
            check=True,
        )

    def test_sql_projection_and_paging(self):
        opened = set()

        def connect(path):
            db = connect_read_only(path)
            if path.samefile(self.source):

                def authorizer(op, table, col, *_):
                    if op == sqlite3.SQLITE_READ and table == "visits":
                        opened.add(col)
                    return sqlite3.SQLITE_OK

                db.set_authorizer(authorizer)
            return db

        with patch("lifedb.registry.connect_read_only", side_effect=connect):
            data = self.client.execute(
                'select("walk",["id"],where=[["birds",">",1]],order_by=["id"],compact=True,limit=1)'
            )["result"]
        self.assertEqual(opened, {"id", "birds"})
        self.assertEqual(data, dict(columns=["id"], rows=[["a"]], page=dict(has_more=True, next_offset=1)))
        self.assertEqual(
            self.client.execute('select("walk",["id"],where=[["birds",">",1]],order_by=["id"],offset=1)')[
                "result"
            ]["items"],
            [{"id": "c"}],
        )

    def test_schema_no_implicit_access(self):
        self.assertNotIn("select", CodeMode(self.root).discover()["functions"])
        tables = self.client.discover("tables")["tables"]
        self.assertEqual(tables["walk"]["fields"], {"id": "TEXT", "place": "TEXT", "birds": "INTEGER"})
        self.assertNotIn("fieldnotes", json.dumps(tables))
        self.assertNotIn("secret", json.dumps(tables))
        for code in [
            'select("walk",["secret"])',
            'select("walk",["id"],where=[["secret","=","private"]])',
            'select("walk",["id"],order_by=["secret"])',
            'select("walk",["*"])',
            'select("walk",["id"],where=[["id","exists","a"]])',
            'select("walk",["id"],limit=201)',
            'select("unknown",["id"])',
            'register("x")',
            'save("x")',
            'select("walk",["id"],sql="1")',
        ]:
            with self.subTest(code=code), self.assertRaises(ValueError):
                self.client.execute(code)
        with self.assertRaises(ValueError):
            self.registry.register("more", "../foo.sqlite", "visits", ["id"], "bad")

    def test_api_persistence_and_isolation(self):
        self.registry.save("walks", self.body, {"place": "trial-placeholder"}, "Look up a place")
        self.assertNotIn(b"trial-placeholder", self.registry.path.read_bytes())
        client = CodeMode(self.root, registry=Registry(self.registry.path, self.root))
        self.assertEqual(
            client.discover("api_walks")["details"]["api_walks"]["parameters"], {"place": "string"}
        )
        self.assertEqual(client.execute('api_walks(place="lake")')["result"], [{"id": "a"}, {"id": "c"}])
        self.assertEqual(client.execute('api_walks(place="forest")')["result"], [{"id": "b"}])
        for program in (
            "api_walks(place=1)",
            'api_walks(x="lake")',
            '[api_walks(place="lake") for i in range(9)]',
        ):
            with self.subTest(program=program), self.assertRaises(ValueError):
                client.execute(program)
        for body in ('open("foo")', 'api_walks(place="lake")', "status()", '"x"*25000'):
            with self.subTest(body=body), self.assertRaises(ValueError):
                self.registry.save("walks", body, {}, "bad", replace=True)
        self.assertEqual(client.execute('len(api_walks(place="lake"))')["result"], 2)
        req = {
            "id": 2,
            "jsonrpc": "2.0",
            "method": "tools/call",
            "params": {"name": "execute", "arguments": {"code": 'api_walks(place="lake")'}},
        }
        response = handle(client, req)["result"]
        self.assertEqual(json.loads(response["content"][0]["text"])["result"], [{"id": "a"}, {"id": "c"}])

    def test_source_scope_can_shrink(self):
        self.registry.save("walks", self.body, {"place": "lake"}, "Visits")
        self.registry.register("walk", "fieldnotes.sqlite", "visits", ["id"], "IDs only", replace=True)
        with self.assertRaises(ValueError):
            self.client.execute('api_walks(place="lake")')
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("ALTER TABLE visits RENAME COLUMN id TO new_id")
        with self.assertRaises(ValueError):
            self.client.execute('select("walk",["id"])')

    def test_adhoc_and_registered_agree(self):
        self.assertEqual(run()["senders"], 7)
