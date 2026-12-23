"""Trusted host configuration shared by CLI and MCP entry points."""

import sys
from pathlib import Path

from . import federation
from .mcp_common import json_text
from .registry import Registry


def options(parser):
    parser.add_argument("--data", type=Path, help="Directory of local indexes")
    parser.add_argument("--registry", type=Path, help="Local field catalog")
    parser.add_argument("--readers", help="Explicitly enabled native sources, comma separated")
    parser.add_argument("--hub", type=Path, help="Hub directory with trusted routes.json")
    parser.add_argument("--announce-to", type=Path, help="Trusted registration channel on the source node")


def catalog(args):
    if args.registry or args.hub:
        return Registry(args.registry, args.data, hub=federation.Hub(args.hub) if args.hub else None)
    return None


def control(parser, args):
    """Admin operations are fixed by the host and are never bound into execute."""
    if args.announce_to and (
        not args.registry
        or not args.data
        or args.hub
        or args.command not in ("announce", "register-source", "unregister-source", "serve")
    ):
        parser.error("--announce-to requires a local catalog and a publishable operation")
    if args.command == "receive":
        if not args.hub or args.data or args.registry or args.readers is not None:
            parser.error("receive requires --hub and a trusted node name")
        hub = federation.Hub(args.hub)
        federation.exchange(
            lambda payload: hub.receive(args.name, payload),
            federation.MAX_CATALOG,
            sys.stdin.buffer,
            sys.stdout.buffer,
        )
        return True
    if args.command == "serve-table":
        if not args.data or not args.registry or args.hub or args.readers is not None:
            parser.error("serve-table requires only --data and --registry")
        node = catalog(args)
        federation.exchange(
            lambda payload: federation.respond(node, payload),
            federation.MAX_REQUEST,
            sys.stdin.buffer,
            sys.stdout.buffer,
        )
        return True
    if args.command == "announce" or (args.command == "serve" and args.announce_to):
        if not args.announce_to:
            parser.error("announce requires --announce-to")
        ack = federation.announce(catalog(args), args.announce_to)
        if args.command == "announce":
            print(json_text(ack))
            return True
    return False
