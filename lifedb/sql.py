"""Read-only SQLite over explicit columns and source-owned projections."""

from __future__ import annotations

import re
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Callable

from . import runtime
from .mcp_common import int_arg, json_text, read_only_uri

SQL_HELP = {
    "description": "Run one read-only SQLite query on the tables in discover('tables').",
    "required": ["statement"],
    "parameters": {
        "statement": "SELECT or WITH. For paging use a stable ORDER BY and LIMIT -1 OFFSET ?.",
        "params": "optional list for ? or dictionary for :name",
        "limit": "page size 1..200, default 50. Check page.has_more before drawing conclusions.",
        "compact": "true for columns and rows instead of items",
    },
    "example": """sql("SELECT id FROM messages WHERE instr(sender_text, ?) ORDER BY sent_at DESC LIMIT 10", ["birds"])""",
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
        raise ValueError("Selected fields do not match the local table")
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
    """Reject extra named bindings that SQLite would silently ignore."""

    def __init__(self, params):
        super().__init__(params)
        self.unused = set(params)

    def __getitem__(self, key):
        self.unused.discard(key)
        return super().__getitem__(key)


def resolve(db, tables, query):
    """Ask SQLite which sources this statement uses before opening any private file."""
    runtime.bounded_json(query, runtime.MAX_INPUT, "Arguments")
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
        if not db.in_transaction:
            # One empty schema per execute(), never a cache of query results or open indexes.
            # Project a placeholder so SQLite reports reads even through JOIN ... USING.
            db.execute("BEGIN")
            db.execute("CREATE TABLE _empty (value)")
            for name, fields in tables.items():
                cols = ",".join(f'value AS "{ident(key)}"' for key in fields)
                db.execute(f'CREATE TEMP VIEW "{name}" AS SELECT {cols} FROM main._empty')
        views = {("main", "_empty"): {name: ("value",) for name in tables}}
        db.set_authorizer(None)
        query_cursor(db, "EXPLAIN " + statement, params, tables, views, used).close()
    except (sqlite3.Error, MemoryError, OverflowError) as exc:
        raise ValueError(f"Check SQL against discover('tables'). {exc}") from None
    if isinstance(params, NamedBindings) and params.unused:
        raise ValueError("Pass only parameters used in the SQL statement")
    if not used:
        raise ValueError("Query a visible table")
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


@dataclass(frozen=True)
class Table:
    """A host-approved projection. The guest never receives filenames or underlying columns."""

    path: Path | None
    name: str
    fields: dict[str, str]
    description: str = ""
    project: Callable | None = None

    def select(self, db, alias):
        if self.project:
            return self.project(db, alias, self.fields)
        if inspect_table(db, self.name, self.fields, alias) != self.fields:
            raise ValueError("Schema changed. Check the source before using it.")
        cols = ",".join(f'"{ident(key)}"' for key in self.fields)
        return f'SELECT {cols} FROM {alias}."{ident(self.name)}"', {self.name: self.fields}


class Database:
    def __init__(self, tables):
        self.tables = dict(tables)
        self.schemas = {source_name(name): table.fields for name, table in self.tables.items()}
        if len({name.lower() for name in self.schemas}) != len(self.tables):
            raise ValueError("Duplicate SQL table name")
        for table in self.tables.values():
            source_name(table.name)
            if not 1 <= len(table.fields) <= 64 or len({ident(k).lower() for k in table.fields}) != len(
                table.fields
            ):
                raise ValueError("Expected 1..64 distinct column names")

    def describe(self):
        return {
            name: {
                "fields": dict(table.fields),
                "description": table.description,
                "available": table.path is None or (table.path.is_file() and not table.path.is_symlink()),
            }
            for name, table in self.tables.items()
        }

    def read_local(self, tables, query):
        """A new connection exposes only the named projections, even when files are shared."""
        try:
            with closing(sqlite3.connect(":memory:", uri=True, cached_statements=0)) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                # A trusted host may supply an ephemeral relation in the empty main database.
                files, views = {None: "main"}, {}
                db.execute("BEGIN")
                for name in tables:
                    path = self.tables[name].path
                    if path not in files:
                        alias = files[path] = f"db{len(files)}"
                        db.execute(f"ATTACH DATABASE ? AS {alias}", (read_only_uri(path),))
                    alias = files[path]
                    select, inputs = self.tables[name].select(db, alias)
                    db.execute(f'CREATE TEMP VIEW "{ident(name)}" AS {select}')
                    for table, columns in inputs.items():
                        views.setdefault((alias, table), {})[name] = columns
                cursor = query_cursor(db, query["statement"], query["params"], tables, views=views)
                return sql_page(cursor, query["limit"], query["compact"])
        except (sqlite3.Error, MemoryError, OSError, OverflowError) as exc:
            raise ValueError(
                "Query refused or source unavailable. Check fields, size and execution time."
            ) from exc

    @contextmanager
    def session(self, run):
        # Statement caching would skip the authorizer on a repeated query.
        with closing(sqlite3.connect(":memory:", cached_statements=0)) as schema:
            yield partial(self.sql, run, schema)

    def sql(self, run, schema, statement, params=(), *, limit=50, compact=False):
        run.charge()
        query = dict(statement=statement, params=params, limit=limit, compact=compact)
        tables = resolve(schema, self.schemas, query)
        source = ", ".join(tables)
        trace = {"function": "sql", "source": source, "error": True}
        run.reads.append(trace)
        page = self.read_local(tables, query)
        runtime.bounded_json(page, MAX_PAGE, "Source page")
        trace.pop("error")
        trace.update(rows=len(page["rows" if compact else "items"]), has_more=page["page"]["has_more"])
        return page
