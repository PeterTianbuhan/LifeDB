"""Commands shared by a standalone index directory and an installed host."""

import json
import sys
from pathlib import Path

from .code import CodeMode
from .mcp_common import json_text
from .runtime import MAX_CODE
from .stdio import serve


def options(cli):
    cli.add_argument("--data", type=Path, help="Directory of prepared indexes")
    cli.add_argument("--scripts", type=Path, help="Separate saved-query database")
    modes = cli.add_subparsers(dest="command", required=True)
    modes.add_parser("serve", help="Read-only MCP over stdio")
    modes.add_parser("discover").add_argument("query", nargs="?", default="")
    modes.add_parser("execute").add_argument("code", nargs="?")
    save = modes.add_parser("save-query", help="Validate and save a parameterized SQL program")
    save.add_argument("name")
    save.add_argument("--script", type=Path, required=True)
    save.add_argument("--example", required=True, help="JSON object for validation. Values are not saved.")
    save.add_argument("--description", required=True)
    save.add_argument("--replace", action="store_true")
    return modes


def run(cli, args, default=None):
    if args.data is not None:
        client = CodeMode(args.data, scripts=args.scripts)
    elif default is not None and args.scripts is None:
        client = default()
    else:
        cli.error("Choose an index directory with --data")
    if args.command == "serve":
        return serve(client)
    if args.command == "save-query":
        result = client.save(
            args.name,
            args.script.read_text(encoding="utf-8"),
            json.loads(args.example),
            args.description,
            replace=args.replace,
        )
    elif args.command == "discover":
        result = client.discover(args.query)
    else:
        result = client.execute(args.code if args.code is not None else sys.stdin.read(MAX_CODE + 1))
    print(json_text(result))
    return 0
