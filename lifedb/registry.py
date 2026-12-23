"""Host-managed SQLite catalog. Only the read side is bound into a query."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from . import runtime
from .mcp_common import connect_read_only, int_arg, json_text

SCHEMA = """
CREATE TABLE IF NOT EXISTS datasets(
  name TEXT PRIMARY KEY, filename TEXT NOT NULL, table_name TEXT NOT NULL,
  fields TEXT NOT NULL, description TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS queries(
  name TEXT PRIMARY KEY, body TEXT NOT NULL, parameters TEXT NOT NULL, description TEXT NOT NULL,
  readers TEXT NOT NULL DEFAULT '[]');
"""
TYPES = {"string": str, "integer": int, "number": float, "boolean": bool}
OPS = {"=", "!=", "<", ">", "<=", ">=", "contains", "in", "is"}
SELECT_HELP = {
    "description": "Read declared columns from one registered table. discover('tables') lists fields. Filters run in SQLite. Use compact=True for column names once and rows as arrays.",
    "parameters": {
        "source": "registered name",
        "fields": "list of column names",
        "where": "AND of [field, operator, value], operators = != < <= > >= contains in is (null)",
        "order_by": "list of fields, prefix - for descending. Include a unique tie breaker for paging.",
        "limit": "1..200 default 50",
        "offset": "0..10000000",
        "compact": "bool",
        "count": "true to count per group of fields. Use fields=[] for one total.",
    },
    "returns": "items and page (has_more, next_offset), or columns, rows and page",
    "example": "select('notes',fields=['id'],where=[['body','contains','birds']],order_by=['-id'])",
}


def ident(name):
    if not isinstance(name, str) or not re.fullmatch("[A-Za-z][A-Za-z0-9_]{0,62}", name):
        raise ValueError("Expected a simple column, table or source name")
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


def scalar(v):
    if v is None or type(v) in (bool, str, float) or type(v) is int and -(2**63) <= v < 2**63:
        return v
    raise ValueError("Expected a scalar filter value")


def predicates(where, allowed):
    if not isinstance(where, list) or len(where) > 32:
        raise ValueError("Expected up to 32 filters")
    sql, params = [], []
    for item in where:
        if not isinstance(item, (list, tuple)) or len(item) != 3:
            raise ValueError("Use [field,operator,value]")
        key, op, v = item
        col = column(key, allowed)
        if not isinstance(op, str) or op not in OPS:
            raise ValueError("Unknown filter operator")
        if op == "contains":
            if not isinstance(v, str) or not v:
                raise ValueError("contains needs nonempty text")
            sql.append(f"instr({col},?) > 0")
            params.append(v)
        elif op == "in":
            if not isinstance(v, list) or len(v) > 200:
                raise ValueError("Use up to 200 values for in")
            sql.append(f"{col} IN ({','.join('?' for _ in v)})")
            params.extend(scalar(x) for x in v)
        else:
            if (op == "is") != (v is None):
                raise ValueError("Use is with null only")
            sql.append(f"{col} {op} ?")
            params.append(scalar(v))
    if len(params) > 900:
        raise ValueError("Too many filter values")
    return (" AND ".join(sql) or "1"), params


def inspect_table(db, table, fields):
    # A schema change must not turn a quoted, missing column into a string literal.
    if (
        table.lower().startswith("sqlite_")
        or not db.execute(
            "SELECT 1 FROM pragma_table_list WHERE schema='main' AND name=? AND type='table'", (table,)
        ).fetchone()
    ):
        raise ValueError("Expected an ordinary SQLite table")
    types = {r[0]: r[1] for r in db.execute("SELECT name,type FROM pragma_table_info(?)", (table,))}
    if not set(fields) <= types.keys():
        raise ValueError("Registered fields do not match the local table")
    return {k: types[k] for k in fields}


def select_page(
    db, table, allowed, fields, *, where=None, order_by=None, limit=50, offset=0, compact=False, count=False
):
    if type(count) is not bool:
        raise ValueError("count must be boolean")
    fields = [] if count and fields == [] else field_list(fields)
    cols = ",".join("t." + column(k, allowed) for k in fields)
    limit = int_arg({"limit": limit}, "limit", 50, 1, 200)
    offset = int_arg({"offset": offset}, "offset", 0, 0, 10_000_000)
    if type(compact) is not bool:
        raise ValueError("compact must be a boolean")
    if order_by is None:
        order_by = []
    if not isinstance(order_by, list) or len(order_by) > 8 or any(not isinstance(k, str) for k in order_by):
        raise ValueError("Expected a list of ordering fields")
    if offset and not order_by:
        raise ValueError("Supply a stable order_by for pagination")
    group = ""
    if count:
        if any(k.lower() == "count" for k in fields):
            raise ValueError("count is reserved for the aggregate")
        group = f" GROUP BY {cols}" if cols else ""
        cols = (cols + "," if cols else "") + 'COUNT(*) AS "count"'
        fields = [*fields, "count"]
    order = [
        column(k.removeprefix("-"), fields if count else allowed) + (" DESC" if k.startswith("-") else " ASC")
        for k in order_by
    ]
    clause, args = predicates([] if where is None else where, allowed)
    sql = f'SELECT {cols} FROM main."{ident(table)}" AS t WHERE {clause}{group}'
    if order:
        sql += " ORDER BY " + ",".join(order)
    rows = db.execute(sql + " LIMIT ? OFFSET ?", [*args, limit + 1, offset]).fetchall()
    more = len(rows) > limit
    page = {"has_more": more, "next_offset": offset + limit if more else None}
    if compact:
        return {"columns": fields, "rows": [list(row) for row in rows[:limit]], "page": page}
    return {"items": [dict(zip(fields, row)) for row in rows[:limit]], "page": page}


class Registry:
    """An explicit local file outside the repository. Never scan for tables or executable files."""

    def __init__(self, path: Path | None, root: Path, *, mounts=None):
        self.path = Path(path).expanduser().absolute() if path is not None else None
        self.mounts = {ident(k): v for k, v in (mounts or {}).items()}
        for m in self.mounts.values():
            ident(m.table)
        self.root = Path(root).expanduser().resolve(strict=True)
        if (self.path is not None and self.path.is_symlink()) or not self.root.is_dir():
            raise ValueError("Expected a local catalog and a directory of indexes")

    def discover(self, query=""):
        return runtime.Access(self, frozenset()).discover(
            query,
            {},
            sources={},
            unavailable=[],
            usage="Use select and saved functions. today/yesterday are UTC+8. Check page.has_more.",
        )

    def new_run(self):
        return runtime.QueryRun(None, {}, access=runtime.Access(self, frozenset()))

    def execute(self, code):
        return self.new_run().execute(code)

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
        if self.path is None or name in self.mounts:
            raise ValueError("Expected a writable local registry and a distinct table alias")
        path = self.root / filename(file)
        if path.resolve() == self.path.resolve():
            raise ValueError("The catalog cannot be its own source")
        with closing(connect_read_only(path)) as db:
            schema = inspect_table(db, ident(table), field_list(fields))
        return self._write("datasets", (ident(name), file, table, json_text(schema), description), replace)

    def snapshot(self):
        tables, queries = {}, {}
        if self.path is None:
            return Snapshot(tables, queries, self.mounts)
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
        return Snapshot(tables, queries, self.mounts)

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
        run = run or self.new_run()
        snapshot = run.access.snapshot
        if snapshot is None or run.access.readers is None:
            raise ValueError("Save a query with an explicitly scoped reader set")
        readers = run.access.readers
        snapshot.invoke(run, (body, params, description, readers), example)
        return "api_" + self._write(
            "queries", (name, body, json_text(params), description, json_text(sorted(readers))), replace
        )


class Snapshot:
    def __init__(self, tables, queries, mounts):
        if tables.keys() & mounts.keys():
            raise ValueError("Duplicate local and mounted table name")
        self.tables, self.queries, self.mounts = tables, queries, mounts

    def describe(self):
        info = {
            name: {
                "fields": schema,
                "description": description,
                "available": path.is_file() and not path.is_symlink(),
            }
            for name, (path, _, schema, description) in self.tables.items()
        }
        if not self.mounts:
            return info
        # Leave healthy sources discoverable even when one of the other nodes is down.
        deadline = time.monotonic() + 6

        def describe_mount(mount):
            try:
                remote = mount.request("describe", timeout=deadline - time.monotonic())
                if not isinstance(remote["fields"], dict) or not isinstance(remote["description"], str):
                    raise ValueError("Invalid table description")
                field_list(list(remote["fields"]))
                return {
                    "fields": remote["fields"],
                    "description": remote["description"],
                    "available": remote["available"] is True,
                    "mounted": True,
                }
            except (ValueError, KeyError, TypeError):
                return {"available": False, "mounted": True, "warning": "Table endpoint unavailable"}

        with ThreadPoolExecutor(max_workers=8) as pool:
            info.update(zip(self.mounts, pool.map(describe_mount, self.mounts.values())))
        return info

    def functions(self, readers):
        result = {
            "select": SELECT_HELP,
            "around": {
                "description": "A UTC+8 interval around an instant",
                "parameters": {"at": "ISO timestamp", "minutes": "1..1440"},
            },
        }
        for name, (_, params, desc, required) in self.queries.items():
            if required <= (readers or frozenset()):
                result[name] = {"description": desc, "parameters": params, "required": list(params)}
        return result

    def select(self, run, source, fields, **options):
        runtime.bounded_json([source, fields, options], runtime.MAX_INPUT, "Arguments")
        if not isinstance(source, str) or (source not in self.tables and source not in self.mounts):
            raise ValueError("Unknown registered source. Check discover(query='tables').")
        if set(options) - {"where", "order_by", "limit", "offset", "compact", "count"}:
            raise ValueError("Check discover(query='select') for options")
        run.charge()
        trace = {"function": "select", "source": source, "error": True}
        run.reads.append(trace)
        if source in self.mounts:
            trace["mounted"] = True
            try:
                page = self.mounts[source].request(
                    "select", fields=fields, options=options, timeout=run.deadline - time.monotonic()
                )
                rows = page.get("rows" if options.get("compact") else "items")
                if (
                    not isinstance(page.get("page"), dict)
                    or type(page["page"].get("has_more")) is not bool
                    or not isinstance(rows, list)
                    or len(rows) > 200
                ):
                    raise ValueError("Malformed response")
            except ValueError as exc:
                raise ValueError(f"Mounted source {source} failed. {exc}") from None
        else:
            path, table, schema, _ = self.tables[source]
            try:
                with closing(connect_read_only(path)) as db:
                    db.execute("BEGIN")
                    if inspect_table(db, table, schema) != schema:
                        raise ValueError(
                            "Registered column types changed. Review the source before using it."
                        )
                    page = select_page(db, table, schema, fields, **options)
            except (sqlite3.Error, OSError) as exc:
                raise ValueError("Registered source unavailable. Check schema and filters.") from exc
        runtime.bounded_json(page, 512 * 1024, "Source page")
        trace.pop("error")
        trace.update(rows=len(page.get("items", page.get("rows", []))), has_more=page["page"]["has_more"])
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
        result = run.evaluate(
            body, {**native, "select": self.reader(run), "around": runtime.around}, params=kwargs
        )
        runtime.bounded_json(result, runtime.MAX_RESULT, "Saved query result")
        return result

    def reader(self, run):
        def select(source, fields, **options):
            return self.select(run, source, fields, **options)

        return select

    def bindings(self, run, readers):
        def bind(recipe):
            def invoke(**params):
                return self.invoke(run, recipe, params)

            return invoke

        return {
            "select": self.reader(run),
            **{k: bind(v) for k, v in self.queries.items() if v[3] <= (readers or frozenset())},
        }
