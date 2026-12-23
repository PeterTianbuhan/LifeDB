"""Command line for the LifeRecord HTTP API.

  python -m liferecord.cli status
  python -m liferecord.cli timeline 2026-11-02 --json
  python -m liferecord.cli hours latest
  python -m liferecord.cli hours 2026-11-02 15
  python -m liferecord.cli summaries 2026-11-02
  python -m liferecord.cli battery --days 7
  python -m liferecord.cli photos --date 2026-11-02
  python -m liferecord.cli put a.jpg b.png --note "午饭"

LIFERECORD_URL defaults to http://127.0.0.1:8787.
LIFERECORD_READ_TOKEN and LIFERECORD_UPLOAD_TOKEN are the same names the server
uses. Each is sent as Authorization: Bearer, never in the URL and never printed.
A public request rejects ?token= (the proxy would log it); this program does not send one.

Reads use the read token. `put` uploads photos with the upload token.
It does not upload audio batches and it does not write summaries.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Optional

DEFAULT_URL = "http://127.0.0.1:8787"
URL_ENV = "LIFERECORD_URL"
TOKEN_ENV = "LIFERECORD_READ_TOKEN"
UPLOAD_TOKEN_ENV = "LIFERECORD_UPLOAD_TOKEN"
TIMEOUT_S = 30

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_UNREACHABLE = 2
EXIT_UNAUTHORIZED = 3
EXIT_NOT_FOUND = 4
EXIT_HTTP = 5


class CliError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise CliError(EXIT_USAGE, message)


def _parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="print JSON on stdout")
    common.add_argument("--url", help=f"server base URL (default ${URL_ENV} or {DEFAULT_URL})")
    parser = _Parser(
        prog="python -m liferecord.cli",
        description="Read the LifeRecord server, or upload photos. Does not upload audio or write summaries.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[common],
        epilog=(
            "exit codes:\n"
            "  0  ok\n"
            "  1  usage, or LIFERECORD_READ_TOKEN is not set\n"
            "  2  server unreachable\n"
            "  3  unauthorized (401)\n"
            "  4  not found (404)\n"
            "  5  other HTTP error"
        ),
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status", parents=[common], help="is recording healthy?")
    commands.add_parser("health", parents=[common], help="is the process up? (/healthz, no token)")
    timeline = commands.add_parser("timeline", parents=[common], help="hourly counts and paths, no private text or coordinates")
    timeline.add_argument("date", help="YYYY-MM-DD in the recording timezone")
    hours = commands.add_parser("hours", parents=[common], help="one hour as Markdown, including speech text")
    hours.add_argument("when", nargs="+", help="'latest', or DATE HOUR (YYYY-MM-DD HH)")
    summaries = commands.add_parser("summaries", parents=[common], help="summaries stored for one day")
    summaries.add_argument("date", help="YYYY-MM-DD")
    battery = commands.add_parser("battery", parents=[common], help="screen-off drain per recording mode")
    battery.add_argument("--days", type=int, default=7, help="how many days back (1-60, default 7)")
    get = commands.add_parser("get", parents=[common], help="GET another read path, such as /v1/hours/latest")
    get.add_argument("path", help="path starting with /; a token query is refused")
    listed = commands.add_parser("photos", parents=[common], help="list photos")
    listed.add_argument("--date", help="YYYY-MM-DD")
    upload = commands.add_parser("put", parents=[common], help="upload jpeg, png, heic, or webp photos")
    upload.add_argument("files", nargs="+", help="image files")
    upload.add_argument("--note", default="", help="short note stored with each photo")
    upload.add_argument("--taken-at", default="", help="ISO time applied to every file; otherwise EXIF, else now")
    return parser


def _redact(message: str) -> str:
    """Usage errors from argparse can echo an argument. A token must not be one of them."""
    for key in (TOKEN_ENV, UPLOAD_TOKEN_ENV):
        token = os.environ.get(key, "").strip()
        if len(token) >= 8 and token in message:
            message = message.replace(token, "***")
    return message


def resolve_base(explicit: Optional[str]) -> str:
    raw = (explicit if explicit is not None else os.environ.get(URL_ENV, "")).strip() or DEFAULT_URL
    _reject_token_in_url(raw)
    parts = urllib.parse.urlsplit(raw)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise CliError(EXIT_USAGE, f"{URL_ENV} must be an http(s) URL")
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    netloc = host + (f":{parts.port}" if parts.port else "")
    return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path.rstrip("/"), "", ""))


def _reject_token_in_url(raw: str) -> None:
    """?token= is rejected on public requests, and a URL is the wrong place for a secret."""
    if "token=" in raw.lower() or urllib.parse.urlsplit(raw).username or urllib.parse.urlsplit(raw).password:
        raise CliError(EXIT_USAGE, f"pass the read token with {TOKEN_ENV}, not in the URL")


def _token(env_name: str) -> str:
    token = os.environ.get(env_name, "").strip()
    if not token:
        raise CliError(EXIT_USAGE, f"set {env_name}")
    # A newline in the token would break the Authorization header.
    if any(ord(ch) < 32 or ch.isspace() for ch in token):
        raise CliError(EXIT_USAGE, f"{env_name} must be one line")
    return token


def read_token() -> str:
    return _token(TOKEN_ENV)


def upload_token() -> str:
    return _token(UPLOAD_TOKEN_ENV)


def _date(value: str) -> str:
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        raise CliError(EXIT_USAGE, "date must be YYYY-MM-DD") from None
    return value


def hours_path(when: list[str]) -> str:
    if when == ["latest"]:
        return "/v1/hours/latest"
    if len(when) != 2:
        raise CliError(EXIT_USAGE, "hours takes 'latest' or DATE HOUR")
    date, hour = when
    if not hour.isdigit() or not 0 <= int(hour) <= 23:
        raise CliError(EXIT_USAGE, "hour must be 00-23")
    return f"/v1/hours/{_date(date)}/{int(hour):02d}"


def parse_get_path(path: str) -> tuple[str, list[tuple[str, str]]]:
    _reject_token_in_url(path)
    if not path.startswith("/") or path.startswith("//"):
        raise CliError(EXIT_USAGE, "path must start with /")
    parts = urllib.parse.urlsplit(path)
    if parts.scheme or parts.netloc:
        raise CliError(EXIT_USAGE, "path must start with /")
    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    if any(key.lower() == "token" for key, _ in query):
        raise CliError(EXIT_USAGE, f"pass the read token with {TOKEN_ENV}, not in the URL")
    return parts.path, query


def command_target(args: argparse.Namespace) -> tuple[str, list[tuple[str, str]]]:
    if args.command == "status":
        return "/v1/status", []
    if args.command == "health":
        return "/healthz", []
    if args.command == "hours":
        return hours_path(args.when), []
    if args.command == "timeline":
        return "/v1/timeline/" + _date(args.date), []
    if args.command == "summaries":
        return "/v1/summaries/" + _date(args.date), []
    if args.command == "battery":
        if not 1 <= args.days <= 60:
            raise CliError(EXIT_USAGE, "--days must be from 1 to 60")
        return "/v1/battery", [("days", str(args.days))]
    if args.command == "get":
        return parse_get_path(args.path)
    if args.command == "photos":
        if args.date:
            return "/v1/photos", [("date", _date(args.date))]
        return "/v1/photos", []
    raise CliError(EXIT_USAGE, "unknown command")


def open_request(request: urllib.request.Request, timeout: float):
    """Open the request directly. A proxy would see the bearer token."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return opener.open(request, timeout=timeout)


def _target_label(path: str, query: list[tuple[str, str]]) -> str:
    if not query:
        return path
    return path + "?" + urllib.parse.urlencode(query)


def fetch(base: str, path: str, query: list[tuple[str, str]], token: Optional[str],
          timeout: float = TIMEOUT_S, method: str = "GET", body: Optional[bytes] = None,
          content_type: Optional[str] = None) -> tuple[str, str]:
    if any(key.lower() == "token" for key, _ in query):
        raise CliError(EXIT_USAGE, f"pass the read token with {TOKEN_ENV}, not in the URL")
    url = base + path + (("?" + urllib.parse.urlencode(query)) if query else "")
    request = urllib.request.Request(url, data=body, method=method)
    if content_type:
        request.add_header("Content-Type", content_type)
    if token is not None:
        # Unredirected: a redirect must not copy the bearer token onto another host.
        request.add_unredirected_header("Authorization", "Bearer " + token)
    label = _target_label(path, query)
    try:
        with open_request(request, timeout) as response:
            raw = response.read()
            content_type = response.headers.get("Content-Type", "")
            status = response.status
    except urllib.error.HTTPError as error:
        with error:
            error.read()
        raise _http_error(error.code, label) from None
    except (urllib.error.URLError, TimeoutError, OSError):
        parts = urllib.parse.urlsplit(base)
        origin = urllib.parse.urlunsplit((parts.scheme, parts.netloc, "", "", ""))
        raise CliError(EXIT_UNREACHABLE, f"cannot reach {origin}") from None
    if status >= 400:
        raise _http_error(status, label)
    try:
        body = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise CliError(EXIT_HTTP, f"server returned {status} for {label} with a non-utf8 body") from None
    return content_type, body


def _http_error(status: int, label: str) -> CliError:
    if status == 401:
        return CliError(EXIT_UNAUTHORIZED, f"unauthorized (401) for {label}")
    if status == 404:
        return CliError(EXIT_NOT_FOUND, f"not found (404) for {label}")
    if status == 413:
        return CliError(EXIT_HTTP, f"too large (413) for {label}")
    if status == 507:
        return CliError(EXIT_HTTP, f"disk full (507) for {label}")
    return CliError(EXIT_HTTP, f"server returned {status} for {label}")


def format_status(body: str) -> str:
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return body if body.endswith("\n") else body + "\n"
    if not isinstance(data, dict):
        return json.dumps(data, ensure_ascii=False) + "\n"
    lines = []
    message = data.get("message")
    if isinstance(message, str) and message:
        lines.append(message)
    lines.append("ok: " + ("yes" if data.get("ok") else "no"))
    if data.get("problem"):
        lines.append(f"problem: {data['problem']}")
    if "last_heartbeat_minutes_ago" in data:
        lines.append(f"last heartbeat: {data['last_heartbeat_minutes_ago']} minutes ago")
    return "\n".join(lines) + "\n"


def render(path: str, content_type: str, body: str, as_json: bool) -> str:
    kind = content_type.split(";")[0].strip().lower()
    if as_json:
        if kind == "application/json":
            try:
                json.loads(body)
            except json.JSONDecodeError:
                text = json.dumps({"text": body}, ensure_ascii=False)
            else:
                text = body
        else:
            text = json.dumps({"text": body}, ensure_ascii=False)
        return text if text.endswith("\n") else text + "\n"
    if kind == "application/json" and path == "/v1/status":
        return format_status(body)
    if kind == "application/json" and path == "/v1/photos":
        return format_photos(body)
    if kind == "application/json" and path == "/healthz":
        try:
            data = json.loads(body)
        except json.JSONDecodeError:
            data = {}
        return "ok\n" if isinstance(data, dict) and data.get("ok") else "not ok\n"
    if kind == "application/json":
        try:
            data = json.loads(body)
        except json.JSONDecodeError:
            return body if body.endswith("\n") else body + "\n"
        return json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    return body if body.endswith("\n") else body + "\n"


def format_photos(body: str) -> str:
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return body if body.endswith("\n") else body + "\n"
    photos = data.get("photos") if isinstance(data, dict) else None
    if not photos:
        return "no photos\n"
    lines = []
    for photo in photos:
        when = str(photo.get("taken_at") or "")[:16].replace("T", " ")
        size = photo.get("bytes") or 0
        amount = f"{size / 1024:.0f} KB" if size < 1024 * 1024 else f"{size / 1024 / 1024:.1f} MB"
        note = str(photo.get("note") or "").replace("\n", " ")
        line = f"{when}  {amount}  {photo.get('id', '')}"
        if note:
            line += "  " + note
        lines.append(line)
    return "\n".join(lines) + "\n"


def format_put(body: str) -> str:
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return body if body.endswith("\n") else body + "\n"
    lines = []
    for photo in (data.get("photos") if isinstance(data, dict) else None) or []:
        if not photo.get("ok"):
            lines.append(f"failed {photo.get('name', '')}: {photo.get('error', 'error')}")
            continue
        word = "duplicate" if photo.get("duplicate") else "stored"
        lines.append(f"{word} {photo.get('date', '')} {photo.get('id', '')}")
    return ("\n".join(lines) if lines else "no photos") + "\n"


def _encode_multipart(note: str, taken_at: str, files: list[tuple[str, bytes]]) -> tuple[str, bytes]:
    boundary = "liferecord" + os.urandom(12).hex()
    chunks: list[bytes] = []

    def field(name: str, value: str) -> None:
        chunks.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode("utf-8"))

    if note:
        field("note", note)
    if taken_at:
        field("taken_at", taken_at)
    for name, data in files:
        safe = name.replace("\\", "/").split("/")[-1]
        safe = "".join(ch for ch in safe if ch not in "\"\r\n") or "photo"
        chunks.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{safe}\"\r\n"
            f"Content-Type: application/octet-stream\r\n\r\n".encode("utf-8")
            + data + b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("ascii"))
    return f"multipart/form-data; boundary={boundary}", b"".join(chunks)


def upload_photos(base: str, args: argparse.Namespace) -> str:
    from .photos import MAX_PHOTO_BYTES, MAX_PHOTOS_PER_REQUEST

    paths = [Path(name) for name in args.files]
    for path in paths:
        if not path.is_file():
            raise CliError(EXIT_USAGE, f"no such file: {path.name}")
    if len(paths) > MAX_PHOTOS_PER_REQUEST:
        raise CliError(EXIT_USAGE, f"at most {MAX_PHOTOS_PER_REQUEST} photos at a time")
    files = []
    for path in paths:
        data = path.read_bytes()
        if len(data) > MAX_PHOTO_BYTES:
            raise CliError(EXIT_USAGE, f"too large: {path.name}")
        files.append((path.name, data))
    content_type, body = _encode_multipart(args.note.strip(), args.taken_at.strip(), files)
    _content_type, payload = fetch(
        base, "/v1/photos", [], upload_token(), timeout=120, method="POST", body=body, content_type=content_type)
    if args.json:
        return payload if payload.endswith("\n") else payload + "\n"
    return format_put(payload)


def _pull_globals(argv: list[str]) -> tuple[bool, Optional[str], list[str]]:
    """Take --json and --url from anywhere on the command line.

    A subparser's default would otherwise overwrite --json when it is written
    before the command name.
    """
    as_json = False
    url = None
    rest: list[str] = []
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "--json":
            as_json = True
        elif arg == "--url":
            index += 1
            if index >= len(argv):
                raise CliError(EXIT_USAGE, "--url needs a value")
            url = argv[index]
        elif arg.startswith("--url="):
            url = arg[len("--url="):]
        elif arg == "--":
            rest.extend(argv[index:])
            break
        else:
            rest.append(arg)
        index += 1
    return as_json, url, rest


def main(argv: Optional[list[str]] = None) -> int:
    try:
        raw = list(sys.argv[1:] if argv is None else argv)
        as_json, url, rest = _pull_globals(raw)
        args = _parser().parse_args(rest)
        args.json = as_json
        if url is not None:
            args.url = url
        base = resolve_base(args.url)
        if args.command == "put":
            sys.stdout.write(_redact(upload_photos(base, args)))
            return EXIT_OK
        path, query = command_target(args)
        token = None if args.command == "health" else read_token()
        content_type, body = fetch(base, path, query, token)
        sys.stdout.write(_redact(render(path, content_type, body, args.json)))
        return EXIT_OK
    except CliError as error:
        print(_redact(error.message), file=sys.stderr)
        return error.code


if __name__ == "__main__":
    sys.exit(main())
