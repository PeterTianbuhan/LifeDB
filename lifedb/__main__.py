"""Explicit import commands are separate from the read-only tools."""

import argparse
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

from .code import CodeMode
from .federation import load_mounts, serve_table
from .mcp_common import json_text
from .registry import Registry
from .stdio import serve


def main():
    os.umask(0o077)
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    cli = argparse.ArgumentParser(prog="python -m lifedb")
    cli.add_argument("--data", type=Path, help="Explicit directory of indexes")
    cli.add_argument(
        "--registry", type=Path, help="Opt into an explicit host-managed catalog outside the source tree"
    )
    cli.add_argument("--readers", help="Comma-separated names of explicitly enabled built-in sources")
    cli.add_argument("--mounts", type=Path, help="Trusted local JSON file with named table endpoints")
    modes = cli.add_subparsers(dest="command", required=True)
    modes.add_parser("demo", help="Generate fictional data and run one query")
    modes.add_parser("serve-table", help="Answer one table request on stdio, then exit")
    modes.add_parser("serve", help="Read-only MCP stdio")
    modes.add_parser("discover").add_argument("query", nargs="?", default="")
    modes.add_parser("execute").add_argument("code", nargs="?")
    register = modes.add_parser("register-source", help="Allow selected fields of a local table")
    register.add_argument("--file", required=True)
    register.add_argument("--table", required=True)
    register.add_argument("--fields", required=True, help="Comma-separated allowlist")
    save = modes.add_parser(
        "save-query", help="Validate a named Monty query against one set of example arguments"
    )
    save.add_argument("--script", type=Path, required=True)
    save.add_argument("--example", required=True, help="JSON object, used for type checking, never saved")
    for mode in (register, save):
        mode.add_argument("name")
        mode.add_argument("--description", required=True)
        mode.add_argument("--replace", action="store_true")
    for name in ("index-chat", "index-git", "index-phone"):
        mode = modes.add_parser(name)
        mode.add_argument("source", type=Path)
        if name == "index-git":
            mode.add_argument("--alias", required=True)
        if name == "index-chat":
            mode.add_argument("--replace", action="store_true")
            mode.add_argument(
                "--from-lifedb", action="store_true", help="Read an existing LifeDB chat database directly"
            )
    args = cli.parse_args()
    directory = args.data
    if args.command == "demo":
        from . import demo

        with tempfile.TemporaryDirectory() as tmp:
            root = directory or Path(tmp)
            demo.create(root)
            print(json_text(CodeMode(root).execute(demo.QUERY)))
        return
    if directory is None:
        cli.error("--data is required")
    if args.command == "serve-table":
        if args.registry is None or args.readers is not None or args.mounts is not None:
            cli.error("serve-table requires only --data and --registry")
        return serve_table(Registry(args.registry, directory), sys.stdin.buffer, sys.stdout.buffer)
    if args.command in ("register-source", "save-query"):
        if args.registry is None:
            cli.error("--registry is required for catalog changes")
        registry = Registry(args.registry, directory, mounts=load_mounts(args.mounts))
        if args.command == "register-source":
            result = registry.register(
                args.name,
                args.file,
                args.table,
                [k.strip() for k in args.fields.split(",")],
                args.description,
                replace=args.replace,
            )
        else:
            # A first saved query may use only native or mounted tables.
            catalog = (
                registry if registry.path.exists() else Registry(None, directory, mounts=registry.mounts)
            )
            result = registry.save(
                args.name,
                args.script.read_text(encoding="utf8"),
                json.loads(args.example),
                args.description,
                run=CodeMode(directory, registry=catalog, readers=args.readers).new_run(),
                replace=args.replace,
            )
    elif args.command.startswith("index-"):
        directory.mkdir(parents=True, exist_ok=True)
        if args.command == "index-chat":
            from .sources import messages

            path = directory / "messages.sqlite"
            if path.exists() and not args.replace:
                cli.error("Snapshot exists. Use --replace with a complete export.")
            if path.exists() and path.samefile(args.source):
                cli.error("Keep the source and the index in different directories.")
            if args.from_lifedb:
                from components.desktop.chat_export import export

                result = messages.load(path, export(args.source))
            else:
                with args.source.open(encoding="utf-8") as f:
                    result = messages.load(path, f)
        elif args.command == "index-git":
            from components.desktop import git_history

            result = git_history.import_local(directory, args.source, args.alias)
        else:
            from .sources import phone

            result = phone.collect(directory / "liferecord.sqlite", args.source)
    else:
        registry = None
        if args.registry or args.mounts:
            registry = Registry(args.registry, directory, mounts=load_mounts(args.mounts))
        client = CodeMode(directory, registry=registry, readers=args.readers)
        if args.command == "serve":
            return serve(client)
        result = (
            client.discover(args.query)
            if args.command == "discover"
            else client.execute(args.code if args.code is not None else sys.stdin.read())
        )
    print(json_text(result))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, sqlite3.Error, OSError) as exc:
        sys.exit(str(exc))
