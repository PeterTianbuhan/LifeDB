import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from experiments.registered import run
from lifedb import CodeMode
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
        self.body = (
            """sql("SELECT id FROM walk WHERE place=:place ORDER BY birds DESC, id", params)["items"]"""
        )

    def test_host_metadata_is_read_only_and_needs_no_disk_file(self):
        from lifedb.registry import Snapshot

        class Metadata(Snapshot):
            def projection(self, db, alias, name):
                db.execute("CREATE TABLE main.sync(n INTEGER)")
                db.execute("INSERT INTO main.sync VALUES (3)")
                return "SELECT n FROM main.sync", {"sync": ["n"]}

        snapshot = Metadata({"status": (None, "sync", {"n": "INTEGER"}, "")}, {}, [])
        self.assertTrue(snapshot.describe()["status"]["available"])
        query = {"params": [], "limit": 10, "compact": False}
        page = snapshot.read_local(snapshot.schemas, dict(query, statement="SELECT n FROM status"))
        self.assertEqual(page["items"], [{"n": 3}])
        with self.assertRaises(ValueError):
            snapshot.read_local(snapshot.schemas, dict(query, statement="DELETE FROM main.sync"))

    def test_host_projection_does_not_grant_its_inputs(self):
        from lifedb.registry import Snapshot

        class Summary(Snapshot):
            def projection(self, db, alias, name):
                return f"SELECT length(secret) AS size FROM {alias}.visits", {"visits": ["secret"]}

        snapshot = Summary({"summary": (self.source, "visits", {"size": "INTEGER"}, "")}, {}, [])
        query = {"params": [], "limit": 10, "compact": False}
        page = snapshot.read_local(snapshot.schemas, dict(query, statement="SELECT size FROM summary"))
        self.assertEqual(page["items"][0]["size"], 7)
        for sql in ("SELECT secret FROM summary", "SELECT secret FROM db0.visits"):
            with self.assertRaises(ValueError):
                snapshot.read_local(snapshot.schemas, dict(query, statement=sql))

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
assert set(db.discover()["functions"]) == {"around", "sql"}
reg.save("birds", 'sql("SELECT birds FROM walk ORDER BY id")["items"]', {}, "Birds", run=db.new_run())
assert db.execute("api_birds()")["result"] == [{"birds": 4}, {"birds": 1}, {"birds": 2}]
assert set(db.discover("sources")["sources"]) == {"walk"}
""",
            ],
            cwd=self.root,
            check=True,
        )

    def test_sql_projection_and_paging(self):
        q = "SELECT id FROM walk WHERE birds > ? ORDER BY id LIMIT -1 OFFSET ?"
        data = self.client.execute(f"sql({q!r}, [1,0], compact=True, limit=1)")["result"]
        self.assertEqual(data, dict(columns=["id"], rows=[["a"]], page=dict(has_more=True)))
        data = self.client.execute(f"sql({q!r}, [1,1], limit=1)")["result"]
        self.assertEqual(data, dict(items=[{"id": "c"}], page=dict(has_more=False)))
        self.assertEqual(
            self.client.execute('sql("SELECT * FROM walk ORDER BY id LIMIT 1")')["result"]["items"],
            [{"id": "a", "place": "lake", "birds": 4}],
        )

    def test_join_across_files_and_distinct_grants(self):
        with closing(sqlite3.connect(self.root / "trips.sqlite")) as db, db:
            db.executescript(
                "CREATE TABLE trips(place TEXT, cost INTEGER); INSERT INTO trips VALUES('lake',9);"
            )
        self.registry.register("trip", "trips.sqlite", "trips", ["place"], "Destinations")
        self.registry.register("ids", "fieldnotes.sqlite", "visits", ["id"], "Only IDs")
        stmt = """
            SELECT trip.place, sum(w.birds) AS total FROM walk AS w
            JOIN ids USING (id) JOIN trip ON w.place=trip.place
            WHERE instr(w.place,:word) OR instr(w.id,:word)
            GROUP BY trip.place
        """
        answer = self.client.execute(f'sql({stmt!r}, {{"word":"a"}})')
        self.assertEqual(answer["result"]["items"], [{"place": "lake", "total": 6}])
        self.assertEqual(answer["reads"][0]["source"], "ids, trip, walk")
        for field in ("ids.place", "trip.cost"):
            with self.assertRaises(ValueError):
                self.client.execute(
                    f'sql("SELECT {field} FROM ids JOIN walk USING(id) JOIN trip USING(place)")'
                )

    def test_single_read_only_statement_and_bound_values(self):
        payload = "lake' OR 1=1 --"
        data = self.client.execute(f'sql("SELECT id FROM walk WHERE place=?", [{payload!r}])')
        self.assertEqual(data["result"]["items"], [])
        self.assertNotIn(payload, json.dumps(data))
        before = self.source.read_bytes()
        for stmt in (
            "DELETE FROM walk",
            "WITH x AS (SELECT id FROM walk) DELETE FROM walk",
            "SELECT id FROM walk; DELETE FROM walk",
            "ATTACH DATABASE ':memory:' AS other",
            "PRAGMA table_list",
            "SELECT * FROM pragma_table_list, walk",
            "SELECT * FROM sqlite_schema, walk",
            "SELECT load_extension('bad') FROM walk",
            "SELECT zeroblob(900000) FROM walk",
            "SELECT a.id,b.id FROM walk a JOIN walk b USING(id)",
            "WITH RECURSIVE x(n) AS (SELECT birds FROM walk UNION ALL SELECT n+1 FROM x) SELECT * FROM x",
        ):
            with self.subTest(sql=stmt), self.assertRaises(ValueError):
                self.client.execute(f"sql({stmt!r})")
        self.assertEqual(self.source.read_bytes(), before)

    def test_schema_no_implicit_access(self):
        self.assertNotIn("sql", CodeMode(self.root).discover()["functions"])
        self.assertNotIn("select", self.client.discover()["functions"])
        self.assertEqual(self.client.discover("sources")["sources"]["walk"]["via"], "sql")
        tables = self.client.discover("tables")["tables"]
        self.assertEqual(tables["walk"]["fields"], {"id": "TEXT", "place": "TEXT", "birds": "INTEGER"})
        self.assertNotIn("fieldnotes", json.dumps(tables))
        self.assertNotIn("secret", json.dumps(tables))
        for stmt in (
            "SELECT secret FROM walk",
            'SELECT "secret" FROM walk',
            "SELECT rowid FROM walk",
            "SELECT id FROM walk WHERE secret IS NOT NULL",
            "SELECT id FROM walk ORDER BY secret",
            "SELECT id FROM walk WHERE EXISTS (SELECT 1 FROM visits)",
            "SELECT id FROM walk UNION SELECT secret FROM db0.visits",
            "SELECT * FROM unknown",
            "SELECT * FROM main.walk",
        ):
            with self.subTest(sql=stmt), self.assertRaises(ValueError):
                self.client.execute(f"sql({stmt!r})")
        for code in [
            'select("walk",["id"])',
            'sql("SELECT id FROM walk",limit=201)',
            'sql("SELECT id FROM walk",compact=1)',
            'sql("SELECT id FROM walk WHERE id=?",[[1]])',
            'sql("SELECT id FROM walk WHERE id=?")',
            'register("x")',
            'save("x")',
        ]:
            with self.subTest(code=code), self.assertRaises(ValueError):
                self.client.execute(code)
        with self.assertRaises(ValueError):
            self.registry.register("more", "../foo.sqlite", "visits", ["id"], "bad")

    def test_sql_names_are_case_insensitive(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.registry.register("Walk", "fieldnotes.sqlite", "visits", ["id"], "Case collision")
        with self.assertRaises(ValueError):
            self.registry.register("sqlite_bad", "fieldnotes.sqlite", "visits", ["id"], "Reserved")
        data = self.client.execute('sql("SELECT COUNT(*) AS n FROM WALK")')
        self.assertEqual(data["result"]["items"], [{"n": 3}])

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
            self.client.execute('sql("SELECT id FROM walk")')

    def test_adhoc_and_registered_agree(self):
        result = run()
        self.assertEqual(result["senders"], 7)
        self.assertEqual(result["rows_read"], 7)
