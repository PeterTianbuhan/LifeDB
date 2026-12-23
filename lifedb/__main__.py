"""Explicit import commands are separate from the read-only tools."""

import argparse
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

from .code import CodeMode
from .mcp_common import json_text
from .stdio import serve


def main():
    os.umask(0o077)
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    cli = argparse.ArgumentParser(prog="python -m lifedb")
    cli.add_argument("--data", type=Path, help="Explicit directory of indexes")
    modes = cli.add_subparsers(dest="command", required=True)
    modes.add_parser("demo", help="Generate fictional data and run one query")
    modes.add_parser("serve", help="Read-only MCP stdio")
    modes.add_parser("discover").add_argument("query", nargs="?", default="")
    modes.add_parser("execute").add_argument("code", nargs="?")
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
    if args.command.startswith("index-"):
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
        client = CodeMode(directory)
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
