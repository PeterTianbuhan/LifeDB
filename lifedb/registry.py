"""Host-managed SQLite catalog. Only the read side is bound into a query."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from functools import partial
from pathlib import Path

from . import runtime
from .access import Access
from .mcp_common import connect_read_only, int_arg, json_text, read_only_uri

SCHEMA = """
CREATE TABLE IF NOT EXISTS datasets(
  name TEXT PRIMARY KEY, filename TEXT NOT NULL, table_name TEXT NOT NULL,
  fields TEXT NOT NULL, description TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS dataset_names ON datasets(name COLLATE NOCASE);
CREATE TABLE IF NOT EXISTS queries(
  name TEXT PRIMARY KEY, body TEXT NOT NULL, parameters TEXT NOT NULL, description TEXT NOT NULL,
  readers TEXT NOT NULL DEFAULT '[]');
"""
TYPES = {"string": str, "integer": int, "number": float, "boolean": bool}
SQL_HELP = {
    "description": "Run one read-only SQLite query on registered tables on one host. See discover('tables'). For mounted tables the statement and parameters go to that host.",
    "required": ["statement"],
    "parameters": {
        "statement": "SELECT or WITH. Use registered table names. For paging use a stable ORDER BY and LIMIT -1 OFFSET ?.",
        "params": "optional list for ? or dictionary for :name",
        "limit": "page size 1..200, default 50. Check page.has_more before drawing conclusions.",
        "compact": "true for columns and rows instead of items",
    },
    "example": """sql("SELECT id FROM notes WHERE instr(body, ?) ORDER BY id DESC", ["birds"])""",
}
FUNCTIONS = frozenset(
    """
    abs avg coalesce count date datetime dense_rank first_value glob group_concat
    hex ifnull iif instr julianday lag last_value lead length like lower ltrim max min
    nullif rank replace round row_number rtrim strftime substr substring sum time
    total trim typeof unixepoch upper
""".split()
)
MAX_PAGE = 512 * 1024


def ident(name):
    if not isinstance(name, str) or not re.fullmatch("[A-Za-z][A-Za-z0-9_]{0,62}", name):
        raise ValueError("Expected a simple column, table or source name")
    return name


def source_name(name):
    if ident(name).lower().startswith("sqlite_"):
        raise ValueError("Source names starting with sqlite_ are reserved")
    return name


def filename(name):
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]+\.sqlite", name):
        raise ValueError("Use a .sqlite filename inside the approved index directory")
    return name


def field_list(names):
    if not isinstance(names, list) or not 1 <= len(names) <= 64:
        raise ValueError("Expected 1..64 column names")
    result = [ident(k) for k in names]
    if len(set(k.lower() for k in result)) != len(result):
        raise ValueError("Duplicate field")
    return result


def column(key, allowed):
    if not isinstance(key, str) or key not in allowed:
        raise ValueError("Unknown field. Check discover(query='tables').")
    return '"' + ident(key) + '"'


def inspect_table(db, table, fields, schema="main"):
    # A schema change must not turn a quoted, missing column into a string literal.
    if (
        table.lower().startswith("sqlite_")
        or not db.execute(
            "SELECT 1 FROM pragma_table_list WHERE schema=? AND name=? AND type='table'", (schema, table)
        ).fetchone()
    ):
        raise ValueError("Expected an ordinary SQLite table")
    types = {r[0]: r[1] for r in db.execute("SELECT name,type FROM pragma_table_info(?,?)", (table, schema))}
    if not set(fields) <= types.keys():
        raise ValueError("Registered fields do not match the local table")
    return {k: types[k] for k in fields}


def query_cursor(db, statement, params, tables, views, used=None):
    """SQLite resolves identifiers. Only host-created views may read the attached files."""

    names = {name.lower(): name for name in tables}

    def authorize(op, table, field, schema, via):
        if op == sqlite3.SQLITE_SELECT or op == sqlite3.SQLITE_FUNCTION and field in FUNCTIONS:
            return sqlite3.SQLITE_OK
        if op == sqlite3.SQLITE_FUNCTION and field == "json_extract" and via in tables:
            return sqlite3.SQLITE_OK
        if op == sqlite3.SQLITE_READ:
            if schema == "temp" and table in tables and field in tables[table]:
                return sqlite3.SQLITE_OK
            grants = views.get((schema, table))
            # count(*) may also generate a column-less read without a view name.
            if grants and not field:
                return sqlite3.SQLITE_OK
            via = names.get(via.lower()) if via else None
            if grants and field in grants.get(via, ()):
                if used is not None:
                    used.add(via)
                return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    deadline = time.monotonic() + 8
    db.set_progress_handler(lambda: time.monotonic() > deadline, 10000)
    db.execute("PRAGMA query_only=ON")
    db.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)
    db.setconfig(sqlite3.SQLITE_DBCONFIG_DQS_DML, False)
    db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_PAGE)
    db.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 64)
    db.setlimit(sqlite3.SQLITE_LIMIT_EXPR_DEPTH, 64)
    db.setlimit(sqlite3.SQLITE_LIMIT_COMPOUND_SELECT, 16)
    db.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 900)
    db.setlimit(sqlite3.SQLITE_LIMIT_VDBE_OP, 100000)
    db.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
    db.set_authorizer(authorize)
    return db.execute(statement, params)


class NamedBindings(dict):
    """SQLite silently ignores extra keys. Never forward them to another host."""

    def __init__(self, params):
        super().__init__(params)
        self.unused = set(params)

    def __getitem__(self, key):
        self.unused.discard(key)
        return super().__getitem__(key)


def resolve(tables, query):
    """Prepare against empty tables. No files are opened and no query is sent during routing."""
    runtime.bounded_json(query, runtime.MAX_INPUT, "Arguments")
    if not isinstance(query, dict) or set(query) != {"statement", "params", "limit", "compact"}:
        raise ValueError("Check discover('sql') for arguments")
    statement, params = query["statement"], query["params"]
    if not isinstance(statement, str) or not re.match(r"\s*(select|with)\b", statement, re.I):
        raise ValueError("Expected one SELECT or WITH query")
    if isinstance(params, dict):
        params = NamedBindings(params)
    elif not isinstance(params, (list, tuple)):
        raise ValueError("Bind values using a list or dictionary")
    int_arg(query, "limit", 50, 1, 200)
    if type(query["compact"]) is not bool:
        raise ValueError("compact must be a boolean")
    used = set()
    try:
        with closing(sqlite3.connect(":memory:")) as db:
            # Project a placeholder through each view. SQLite then reports the originating
            # view even for JOIN ... USING where no result column names the joined table.
            db.execute("CREATE TABLE _empty (value)")
            for name, fields in tables.items():
                cols = ",".join(f'value AS "{ident(key)}"' for key in fields)
                db.execute(f'CREATE TEMP VIEW "{name}" AS SELECT {cols} FROM main._empty')
            views = {("main", "_empty"): {name: ("value",) for name in tables}}
            query_cursor(db, "EXPLAIN " + statement, params, tables, views, used)
    except (sqlite3.Error, MemoryError, OverflowError) as exc:
        raise ValueError(f"Check SQL against discover('tables'). {exc}") from None
    if isinstance(params, NamedBindings) and params.unused:
        raise ValueError("Pass only parameters used in the SQL statement")
    if not used:
        raise ValueError("Query a registered table")
    return {name: tables[name] for name in sorted(used)}


def sql_page(cursor, limit, compact):
    fields = [item[0] for item in cursor.description]
    if len(set(k.lower() for k in fields)) != len(fields):
        raise ValueError("Use AS for unique output column names")
    rows, size, more = [], 0, False
    for row in cursor:
        if len(rows) == limit:
            more = True
            break
        item = list(row) if compact else dict(zip(fields, row))
        if any(isinstance(v, bytes) for v in row):
            raise ValueError("Use hex() or length() for binary values")
        size += len(json_text(item).encode())
        if size > MAX_PAGE:
            raise ValueError("Source page too large. Select fewer rows or columns.")
        rows.append(item)
    page = {"columns": fields, "rows": rows} if compact else {"items": rows}
    return {**page, "page": {"has_more": more}}


class Registry:
    """An explicit local file outside the repository. Never scan for tables or executable files."""

    def __init__(self, path: Path | None, root: Path, *, hub=None):
        self.path = Path(path).expanduser().absolute() if path is not None else None
        self.hub = hub
        self.root = Path(root).expanduser().resolve(strict=True)
        if (self.path is not None and self.path.is_symlink()) or not self.root.is_dir():
            raise ValueError("Expected a local catalog and a directory of indexes")

    def _write(self, table, row, replace):
        if self.path is None:
            raise ValueError("Specify a local registry for writes")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            tables = {t[0] for t in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
            if tables and tables != {"datasets", "queries"}:
                raise ValueError("Use a dedicated registry file")
            db.executescript(SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            if "readers" not in {r[1] for r in db.execute("PRAGMA table_info(queries)")}:
                db.execute("ALTER TABLE queries ADD COLUMN readers TEXT NOT NULL DEFAULT '[]'")
            command = "INSERT OR REPLACE" if replace else "INSERT"
            db.execute(f"{command} INTO {table} VALUES ({','.join('?' for _ in row)})", row)
        return row[0]

    def register(self, name, file, table, fields, description, *, replace=False):
        if self.path is None:
            raise ValueError("Expected a writable local registry")
        path = self.root / filename(file)
        if path.resolve() == self.path.resolve():
            raise ValueError("The catalog cannot be its own source")
        with closing(connect_read_only(path)) as db:
            schema = inspect_table(db, ident(table), field_list(fields))
        return self._write(
            "datasets", (source_name(name), file, table, json_text(schema), description), replace
        )

    def unregister(self, name):
        """Forget a local grant. Never modify the index."""
        if self.path is None or not self.path.is_file():
            raise ValueError("Missing registry")
        with closing(sqlite3.connect(self.path)) as db, db:
            if db.execute("DELETE FROM datasets WHERE name=?", (ident(name),)).rowcount != 1:
                raise ValueError("Unknown registered table")
        return name

    def snapshot(self):
        tables, queries = {}, {}
        nodes = self.hub.nodes() if self.hub is not None else []
        if self.path is None:
            return Snapshot(tables, queries, nodes)
        with closing(connect_read_only(self.path)) as db:
            db.execute("BEGIN")
            for name, file, table, raw, description in db.execute("SELECT * FROM datasets ORDER BY name"):
                schema = json.loads(raw)
                field_list(list(schema))
                path = self.root / filename(file)
                if path.resolve() == self.path.resolve():
                    raise ValueError("Invalid index")
                tables[ident(name)] = (path, ident(table), schema, description)
            for row in db.execute("SELECT * FROM queries ORDER BY name"):
                raw_readers = row["readers"] if "readers" in row.keys() else "[]"
                readers = frozenset(ident(k) for k in json.loads(raw_readers))
                queries["api_" + ident(row["name"])] = (
                    row["body"],
                    json.loads(row["parameters"]),
                    row["description"],
                    readers,
                )
        return Snapshot(tables, queries, nodes)

    def save(self, name, body, example, description, *, replace=False, run=None):
        """Run the proposed API with real parameter types before saving. Do not store example values."""
        if not isinstance(example, dict) or len(example) > 32:
            raise ValueError("Use a JSON object with up to 32 scalar parameters")
        params = {}
        for k, v in example.items():
            kind = next((t for t, cls in TYPES.items() if type(v) is cls), None)
            if kind is None:
                raise ValueError("Use scalar API parameters")
            params[ident(k)] = kind
        name = ident(name)
        run = run or runtime.QueryRun(None, {}, access=Access(self, frozenset()))
        snapshot = run.access.snapshot
        if snapshot is None or run.access.readers is None:
            raise ValueError("Save a query with an explicitly scoped reader set")
        readers = run.access.readers
        snapshot.invoke(run, (body, params, description, readers), example)
        return "api_" + self._write(
            "queries", (name, body, json_text(params), description, json_text(sorted(readers))), replace
        )


class Snapshot:
    def __init__(self, tables, queries, nodes):
        self.tables, self.queries, self.nodes = tables, queries, nodes
        self.remote = {name: node for node in nodes for name in node.tables}
        self.schemas = {name: spec[2] for name, spec in tables.items()}
        self.schemas.update({name: node.tables[name]["fields"] for name, node in self.remote.items()})
        if len({k.lower() for k in self.schemas}) != len(tables) + len(self.remote):
            raise ValueError("Duplicate local and registered node table names")

    def describe(self):
        info = {
            name: {
                "fields": schema,
                "description": description,
                "available": path is None or (path.is_file() and not path.is_symlink()),
            }
            for name, (path, _, schema, description) in self.tables.items()
        }
        if self.nodes:
            deadline = time.monotonic() + 6
            with ThreadPoolExecutor(max_workers=8) as pool:
                for tables in pool.map(lambda node: node.describe(deadline), self.nodes):
                    info.update(tables)
        return info

    def functions(self, readers):
        result = {"sql": SQL_HELP}
        for name, (_, params, desc, required) in self.queries.items():
            if required <= (readers or frozenset()):
                result[name] = {"description": desc, "parameters": params, "required": list(params)}
        return result

    def projection(self, db, alias, name):
        """Trusted host SQL and its input grants. Never accept definitions from a caller or index."""
        _, table, fields, _ = self.tables[name]
        if inspect_table(db, table, fields, alias) != fields:
            raise ValueError("Registered schema changed. Review the source before using it.")
        cols = ",".join(f'"{ident(key)}"' for key in fields)
        return f'SELECT {cols} FROM {alias}."{ident(table)}"', {table: fields}

    def read_local(self, tables, query):
        """A new connection exposes only the named projections, even when files are shared."""
        try:
            with closing(sqlite3.connect(":memory:", uri=True, cached_statements=0)) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                # A trusted host may supply an ephemeral relation in the empty main database.
                files, views = {None: "main"}, {}
                db.execute("BEGIN")
                for name in tables:
                    path = self.tables[name][0]
                    if path not in files:
                        alias = files[path] = f"db{len(files)}"
                        db.execute(f"ATTACH DATABASE ? AS {alias}", (read_only_uri(path),))
                    alias = files[path]
                    select, inputs = self.projection(db, alias, name)
                    db.execute(f'CREATE TEMP VIEW "{ident(name)}" AS {select}')
                    for table, columns in inputs.items():
                        views.setdefault((alias, table), {})[name] = columns
                cursor = query_cursor(db, query["statement"], query["params"], tables, views=views)
                return sql_page(cursor, query["limit"], query["compact"])
        except (sqlite3.Error, MemoryError, OSError, OverflowError) as exc:
            raise ValueError(
                "Query refused or source unavailable. Check fields, size and execution time."
            ) from exc

    def sql(self, run, statement, params=(), *, limit=50, compact=False):
        run.charge()
        query = dict(statement=statement, params=params, limit=limit, compact=compact)
        tables = resolve(self.schemas, query)
        source = ", ".join(tables)
        node = self.remote.get(next(iter(tables)))
        if any(self.remote.get(name) is not node for name in tables):
            raise ValueError("Query each host separately and combine the results in the script")
        trace = {"function": "sql", "source": source, "error": True}
        run.reads.append(trace)
        if node is not None:
            trace.update(mounted=True, node=node.name)
            try:
                page = node.sql(tables, query, run.deadline - time.monotonic())
                rows = page.get("rows" if compact else "items")
                if (
                    not isinstance(page.get("page"), dict)
                    or type(page["page"].get("has_more")) is not bool
                    or not isinstance(rows, list)
                    or len(rows) > limit
                ):
                    raise ValueError("Malformed response")
            except ValueError as exc:
                raise ValueError(f"Mounted source {source} failed. {exc}") from None
        else:
            page = self.read_local(tables, query)
        runtime.bounded_json(page, MAX_PAGE, "Source page")
        trace.pop("error")
        trace.update(rows=len(page["rows" if compact else "items"]), has_more=page["page"]["has_more"])
        return page

    def invoke(self, run, recipe, kwargs):
        body, params, _, readers = recipe
        runtime.bounded_json(kwargs, runtime.MAX_INPUT, "Arguments")
        if set(kwargs) != set(params) or any(type(kwargs[k]) is not TYPES[t] for k, t in params.items()):
            raise ValueError("Check the saved query's parameters in discover()")
        run.charge()
        if not readers <= (run.access.readers or frozenset()):
            raise ValueError("Saved query requires readers not enabled here")
        # Never inherit a broader set of readers from the caller, or bind other saved programs.
        native = run.access.native(run, readers)
        result = run.evaluate(body, {**native, "sql": partial(self.sql, run)}, params=kwargs)
        runtime.bounded_json(result, runtime.MAX_RESULT, "Saved query result")
        return result

    def bindings(self, run, readers):
        def bind(recipe):
            def invoke(**params):
                return self.invoke(run, recipe, params)

            return invoke

        return {
            "sql": partial(self.sql, run),
            **{k: bind(v) for k, v in self.queries.items() if v[3] <= (readers or frozenset())},
        }
