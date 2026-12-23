"""HTTP API. Standard library only; put Caddy or nginx in front for HTTPS.

Phone (upload token, header Authorization: Bearer):
  PUT  /v1/batches/{batch}/files/{name}     body = file bytes, header X-Sha256 if the phone has it
  POST /v1/batches/{batch}/commit           body = manifest.json, 409 lists missing or mismatched files
  POST /v1/heartbeat                        body = status JSON

the client (read token, header Authorization: Bearer):
  GET  /v1/status                           is recording healthy? (watchdog)
  GET  /v1/timeline/{YYYY-MM-DD}             compact hour counts and drill-down paths, as JSON
  GET  /v1/hours/latest                     the last finished hour, as Markdown
  GET  /v1/hours/{YYYY-MM-DD}/{HH}          one hour, as Markdown
  PUT  /v1/summaries/{YYYY-MM-DD}/{HH}      store the summary the client wrote (Markdown body)
  GET  /v1/summaries/{YYYY-MM-DD}           all summaries of one day
  GET  /v1/audio?start=YYYY-MM-DDTHH:MM:SS&seconds=30   short MP3 (direct loopback + read header only)
  GET  /v1/battery?days=7                   screen-off drain per recording mode

Photos (upload token to write, read token to read; Bearer header only on upload):
  GET  /photos/                             installable phone page (camera, or share into it)
  GET  /photos/manifest.webmanifest        share target: POST multipart to /photos/share
  POST /v1/photos                           multipart jpeg/png/heic/webp, optional note and taken_at
  GET  /v1/photos?date=YYYY-MM-DD           list photos (omit date for all)
  GET  /v1/photos/<sha256>                  one image

CLI: python -m liferecord.cli --help. It sends Authorization: Bearer
and does not put the token in the URL. `put` uploads photos with the upload token.

The read token is also accepted as ?token=, but only on a direct connection from
loopback or the tailnet (no X-Forwarded-For / Forwarded). Caddy and Tailscale
Funnel set that header, so a public URL must use the Authorization header.
A bot that can only open a link should use http://127.0.0.1:<port>/v1/...?token=
on this machine, not the Funnel hostname.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import ipaddress
import json
import logging
import math
import os
import re
import subprocess
import tempfile
import threading
import time
import urllib.parse
from datetime import datetime, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

from .asr import AsrConfig, make_transcriber
from .battery import report as battery_report
from .bundle import HourBundle, day_timeline
from . import audio, defaults, photos, updates
from .processor import BackgroundWorker, Processor
from .store import (
    BATCH_RE, FILE_RE, Store, append_jsonl_capped, cleanup_incoming, incoming_usage,
    read_last_json, trim_jsonl, write_json_atomic, write_text_atomic,
)

log = logging.getLogger("liferecord")

MAX_FILE_BYTES = 200 * 1024 * 1024
MAX_SMALL_BODY = 1024 * 1024
MAX_HEARTBEAT_BYTES = 16 * 1024
HEARTBEAT_KEEP = 2000
HEARTBEAT_LATE_S = 25 * 60
MAX_INCOMING_BATCHES = 64
MAX_INCOMING_BYTES = 2 * 1024 * 1024 * 1024
DEFAULT_ASR_BACKEND = "sensevoice"
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
HOUR_RE = re.compile(r"^\d{2}$")
_TAILSCALE4 = ipaddress.ip_network("100.64.0.0/10")
_TAILSCALE6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")


class Config:
    def __init__(self, store: Store, upload_token: str, read_token: str, processor: Processor,
                 worker: Optional[BackgroundWorker]):
        self.store = store
        self.upload_token = upload_token
        self.releases = Path(__file__).resolve().parents[1] / "releases" / "android"
        self.read_token = read_token
        self.processor = processor
        self.worker = worker


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def query_token_ok(peer: str, forwarded: str) -> bool:
    """True when ?token= is safe: direct loopback or tailnet, not a proxied request.

    Proxied requests (Caddy, Tailscale Funnel) set X-Forwarded-For or Forwarded.
    The token would otherwise land in those access logs, in Referer, and in
    browser history, and it can read location, transcripts and payment summaries.
    """
    if forwarded.strip():
        return False
    try:
        ip = ipaddress.ip_address(peer.split("%", 1)[0])
    except ValueError:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    if ip.is_loopback:
        return True
    if ip.version == 4:
        return ip in _TAILSCALE4
    return ip in _TAILSCALE6


def parse_heartbeat(body: bytes) -> tuple[Optional[dict], Optional[str]]:
    """A small JSON object, or (None, reason). Reason is too large / bad json / bad heartbeat."""
    if len(body) > MAX_HEARTBEAT_BYTES:
        return None, "too large"
    try:
        status = json.loads(body)
    except json.JSONDecodeError:
        return None, "bad json"
    if not isinstance(status, dict) or not _heartbeat_shape(status):
        return None, "bad heartbeat"
    return status, None


def _heartbeat_shape(value, depth: int = 0) -> bool:
    if isinstance(value, dict):
        if depth > 3 or len(value) > 32:
            return False
        return all(isinstance(key, str) and 0 < len(key) <= 64 and _heartbeat_shape(item, depth + 1)
                   for key, item in value.items())
    if isinstance(value, list):
        if depth > 3 or len(value) > 32:
            return False
        return all(_heartbeat_shape(item, depth + 1) for item in value)
    if isinstance(value, str):
        return len(value) <= 2000
    if value is None or isinstance(value, bool):
        return True
    if isinstance(value, int):
        return abs(value) <= 10 ** 15
    if isinstance(value, float):
        return math.isfinite(value)
    return False


def watchdog(store: Store, now: Optional[float] = None) -> dict:
    """Decides whether recording looks healthy."""
    now = time.time() if now is None else now
    last = read_last_json(store.state / "heartbeats.jsonl")
    received = last.get("received_at") if isinstance(last, dict) else None
    if isinstance(received, bool) or not isinstance(received, (int, float)):
        return {"ok": False, "problem": "never_seen", "message": "还没有收到过手机的心跳。"}
    age_min = round((now - received) / 60)
    base = {"last_heartbeat_minutes_ago": age_min, "last": last}
    if not last.get("want_running"):
        return {**base, "ok": True, "problem": None, "message": "你自己停止了记录。"}
    if now - received > HEARTBEAT_LATE_S:
        return {**base, "ok": False, "problem": "silent",
                "message": f"手机已经 {age_min} 分钟没有消息了。可能是记录被系统杀掉、手机没网或没电。打开下拉菜单点一下「生活记录」。"}
    if not last.get("recording"):
        return {**base, "ok": False, "problem": "stopped",
                "message": "记录被系统停掉了，后台没法自己恢复。打开下拉菜单点一下「生活记录」。"}
    if last.get("audio_quality") != "off" and not last.get("microphone_ok", True):
        return {**base, "ok": False, "problem": "microphone",
                "message": "手机在记录，但麦克风只收到静音。打开 App，停止再开始一次。"}
    pending = last.get("pending_batches") or 0
    if isinstance(pending, bool) or not isinstance(pending, (int, float)):
        pending = 0
    if pending >= 6:
        return {**base, "ok": False, "problem": "backlog",
                "message": f"手机上积压了 {pending:g} 批数据没传上来：{last.get('last_upload_error') or '原因不明'}"}
    return {**base, "ok": True, "problem": None, "message": "正常。"}


def make_handler(config: Config):
    store = config.store
    audio_slots = threading.BoundedSemaphore(2)

    class Handler(BaseHTTPRequestHandler):
        server_version = "liferecord/2"
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):  # noqa: A002 - signature from the base class
            if "/v1/audio" in format % args:
                return  # Do not log recording times or query strings.
            if "/updates/android/install/" not in format % args:
                log.info("%s %s", self.address_string(), re.sub(r"token=[^&\s]+", "token=***", format % args))

        # ---- plumbing ----------------------------------------------------------------------

        def _forwarded(self) -> str:
            return self.headers.get("X-Forwarded-For") or self.headers.get("Forwarded") or ""

        def _auth(self, *tokens: str, allow_query: bool = False) -> bool:
            header = self.headers.get("Authorization", "")
            given = header[7:] if header.startswith("Bearer ") else ""
            if allow_query:
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                query_token = (query.get("token") or [""])[0]
                if query_token and not query_token_ok(self.client_address[0], self._forwarded()):
                    # Reject even when the header is also valid, so a public link stops working
                    # instead of quietly leaving the token in the proxy logs.
                    self._close_if_body()
                    self._send(HTTPStatus.UNAUTHORIZED, {"error": "query token not allowed"})
                    return False
                if not given:
                    given = query_token
            if given and any(token and hmac.compare_digest(given, token) for token in tokens):
                return True
            self._close_if_body()
            self._send(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
            return False

        def _close_if_body(self) -> None:
            """We are answering without reading a body. Keep-alive would desync, so close."""
            if self.headers.get("Content-Length") not in (None, "", "0"):
                self.close_connection = True

        def _send(self, status: int, body, content_type: str = "application/json; charset=utf-8",
                  headers: Optional[dict] = None) -> None:
            if isinstance(body, bytes):
                data = body
            elif isinstance(body, str):
                data = body.encode("utf-8")
            else:
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(data)

        def _query_token(self) -> str:
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            return (query.get("token") or [""])[0]

        def _length(self, limit: int) -> Optional[int]:
            try:
                length = int(self.headers.get("Content-Length", "-1"))
            except ValueError:
                length = -1
            if length < 0 or length > limit:
                self.close_connection = True
                self._send(HTTPStatus.REQUEST_ENTITY_TOO_LARGE if length > limit else HTTPStatus.LENGTH_REQUIRED,
                           {"error": "bad length"})
                return None
            return length

        def _read_body(self, limit: int) -> Optional[bytes]:
            length = self._length(limit)
            if length is None:
                return None
            data = bytearray()
            while len(data) < length:
                chunk = self.rfile.read(min(length - len(data), 1024 * 1024))
                if not chunk:
                    self.close_connection = True
                    self._send(HTTPStatus.BAD_REQUEST, {"error": "incomplete"})
                    return None
                data += chunk
            return bytes(data)

        def _discard(self, limit: int) -> bool:
            """Read and drop a body so the next request on a keep-alive connection is aligned."""
            length = self._length(limit)
            if length is None:
                return False
            remaining = length
            while remaining:
                chunk = self.rfile.read(min(remaining, 1024 * 1024))
                if not chunk:
                    self.close_connection = True
                    self._send(HTTPStatus.BAD_REQUEST, {"error": "incomplete"})
                    return False
                remaining -= len(chunk)
            return True

        def _parts(self) -> list[str]:
            return [part for part in self.path.split("?")[0].split("/") if part]

        def _incoming_full(self, batch: str, name: str) -> bool:
            batches, total = incoming_usage(store)
            new_batch = not (store.incoming / batch).exists()
            try:
                extra = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                extra = 0
            current = store.incoming / batch / name
            try:
                already = current.stat().st_size if current.is_file() else 0
            except OSError:
                already = 0
            over_bytes = total - already + max(extra, 0) > MAX_INCOMING_BYTES
            return (new_batch and batches >= MAX_INCOMING_BATCHES) or over_bytes

        # ---- routes ------------------------------------------------------------------------

        def do_GET(self):  # noqa: N802
            parts = self._parts()
            if parts == ["healthz"]:
                return self._send(HTTPStatus.OK, {"ok": True})
            if parts[:3] == ["v1", "updates", "android"]:
                return updates.serve(self, config, parts[3:])
            if parts == ["v1", "audio"]:
                return self._audio_clip()
            if self._photo_app():
                return
            if not self._auth(config.read_token, allow_query=True):
                return
            if parts == ["v1", "status"]:
                return self._send(HTTPStatus.OK, watchdog(store))
            if len(parts) == 3 and parts[:2] == ["v1", "timeline"]:
                try:
                    timeline = day_timeline(config.processor, parts[2])
                except (ValueError, OverflowError):
                    return self._send(HTTPStatus.BAD_REQUEST, {"error": "expected a valid date YYYY-MM-DD"})
                return self._send(HTTPStatus.OK, timeline, headers={"Cache-Control": "private, no-store"})
            if parts == ["v1", "battery"]:
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                days = int((query.get("days") or ["7"])[0]) if (query.get("days") or ["7"])[0].isdigit() else 7
                return self._send(HTTPStatus.OK, battery_report(config.processor, min(days, 60)),
                                  "text/markdown; charset=utf-8")
            if parts == ["v1", "hours", "latest"]:
                previous = datetime.now(config.processor.tz) - timedelta(hours=1)
                return self._hour(previous.strftime("%Y-%m-%d"), previous.strftime("%H"))
            if len(parts) == 4 and parts[:2] == ["v1", "hours"] and DATE_RE.match(parts[2]) and HOUR_RE.match(parts[3]):
                return self._hour(parts[2], parts[3])
            if len(parts) == 3 and parts[:2] == ["v1", "summaries"] and DATE_RE.match(parts[2]):
                directory = store.summaries / parts[2]
                chunks = []
                for path in sorted(directory.glob("*.md")) if directory.exists() else []:
                    chunks.append(path.read_text(encoding="utf-8").strip())
                return self._send(HTTPStatus.OK, "\n\n".join(chunks) or "（这一天还没有摘要）",
                                  "text/markdown; charset=utf-8")
            if parts == ["v1", "photos"]:
                return self._list_photos()
            if len(parts) == 3 and parts[:2] == ["v1", "photos"] and photos.ID_RE.match(parts[2]):
                return self._fetch_photo(parts[2])
            self._send(HTTPStatus.NOT_FOUND, {"error": "not found"})

        def _audio_clip(self):
            if not self._auth(config.read_token):
                return
            if (not ipaddress.ip_address(self.client_address[0]).is_loopback
                    or "Forwarded" in self.headers or "X-Forwarded-For" in self.headers):
                return self._send(HTTPStatus.FORBIDDEN, {"error": "direct loopback only"})
            try:
                params = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query, keep_blank_values=True,
                                              strict_parsing=True, max_num_fields=2)
                if set(params) - {"start", "seconds"} or any(len(v) != 1 for v in params.values()):
                    raise ValueError
                start, seconds = audio.window(params["start"][0], params.get("seconds", ["30"])[0])
            except (KeyError, ValueError):
                return self._send(HTTPStatus.BAD_REQUEST, {"error": "Beijing start YYYY-MM-DDTHH:MM:SS, seconds 1..60"})
            if not audio_slots.acquire(blocking=False):
                return self._send(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "audio busy"})
            try:
                data, gaps = audio.clip(store.root, start, seconds)
            except LookupError:
                return self._send(HTTPStatus.NOT_FOUND, {"error": "no recording for this window"})
            except (OSError, RuntimeError, subprocess.SubprocessError):
                return self._send(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "cannot read recording"})
            finally:
                audio_slots.release()
            return self._send(HTTPStatus.OK, data, "audio/mpeg", {
                "Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff",
                "X-Audio-Start-Ms": str(start),
                "X-Audio-Gaps-Ms": json.dumps(gaps, separators=(",", ":")),
            })

        def _list_photos(self):
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            raw = (query.get("date") or [""])[0]
            if raw and not photos.DATE_RE.match(raw):
                return self._send(HTTPStatus.BAD_REQUEST, {"error": "bad date"})
            items = photos.list_photos(store, raw or None)
            body = {"photos": items}
            if raw:
                body["date"] = raw
            return self._send(HTTPStatus.OK, body)

        def _fetch_photo(self, photo_id: str):
            found = photos.photo_file(store, photo_id)
            if found is None:
                return self._send(HTTPStatus.NOT_FOUND, {"error": "not found"})
            path, content_type = found
            return self._send(HTTPStatus.OK, path.read_bytes(), content_type, {
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private",
            })

        def _hour(self, date: str, hour: str):
            bundle = HourBundle(config.processor, date, hour)
            text = bundle.markdown() if bundle.has_data() else f"# {date} {hour}:00\n\n这一小时没有数据。\n"
            self._send(HTTPStatus.OK, text, "text/markdown; charset=utf-8")

        def do_PUT(self):  # noqa: N802
            parts = self._parts()
            if len(parts) == 5 and parts[:2] == ["v1", "batches"] and parts[3] == "files":
                if not self._auth(config.upload_token):
                    return
                return self._put_file(parts[2], parts[4])
            if len(parts) == 4 and parts[:2] == ["v1", "summaries"] and DATE_RE.match(parts[2]) and HOUR_RE.match(parts[3]):
                if not self._auth(config.read_token, allow_query=True):
                    return
                body = self._read_body(MAX_SMALL_BODY)
                if body is None:
                    return
                write_text_atomic(store.summaries / parts[2] / f"{parts[3]}.md", body.decode("utf-8"))
                return self._send(HTTPStatus.OK, {"ok": True})
            self._close_if_body()
            self._send(HTTPStatus.NOT_FOUND, {"error": "not found"})

        def _put_file(self, batch: str, name: str):
            bad_name = not BATCH_RE.match(batch) or not FILE_RE.match(name) or name == "manifest.json"
            if bad_name or (store.batches / batch).exists():
                if not self._discard(MAX_FILE_BYTES):
                    return
                if bad_name:
                    return self._send(HTTPStatus.BAD_REQUEST, {"error": "bad name"})
                return self._send(HTTPStatus.OK, {"ok": True, "already": "committed"})
            if self._incoming_full(batch, name):
                if not self._discard(MAX_FILE_BYTES):
                    return
                return self._send(HTTPStatus.INSUFFICIENT_STORAGE, {"error": "incoming full"})
            length = self._length(MAX_FILE_BYTES)
            if length is None:
                return
            # Uploader.java sends a per-file digest. Clients may defer verification
            # to commit, which checks every file against the manifest.
            expected = self.headers.get("X-Sha256", "").strip().lower()
            target_dir = store.incoming / batch
            target_dir.mkdir(parents=True, exist_ok=True)
            _fd, temp_name = tempfile.mkstemp(prefix=f".{name}.", suffix=".part", dir=target_dir)
            temp = Path(temp_name)
            try:
                digest = hashlib.sha256()
                remaining = length
                with os.fdopen(_fd, "wb") as handle:
                    while remaining > 0:
                        chunk = self.rfile.read(min(remaining, 1024 * 1024))
                        if not chunk:
                            self.close_connection = True
                            return self._send(HTTPStatus.BAD_REQUEST, {"error": "incomplete or checksum mismatch"})
                        handle.write(chunk)
                        digest.update(chunk)
                        remaining -= len(chunk)
                if expected and digest.hexdigest() != expected:
                    return self._send(HTTPStatus.BAD_REQUEST, {"error": "incomplete or checksum mismatch"})
                os.replace(temp, target_dir / name)
            finally:
                temp.unlink(missing_ok=True)
            self._send(HTTPStatus.OK, {"ok": True})

        def _photo_app(self) -> bool:
            """The installable page and its manifest, worker, and icons. No token: the page stores it."""
            path = self.path.split("?", 1)[0]
            if path == "/photos":
                # The worker's scope is /photos/, which does not cover /photos without the slash.
                self.send_response(HTTPStatus.FOUND)
                self.send_header("Location", "/photos/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return True
            if path == "/photos/":
                self._send(HTTPStatus.OK, photos.PAGE_HTML, "text/html; charset=utf-8", photos.PAGE_HEADERS)
                return True
            if path == "/photos/manifest.webmanifest":
                self._send(HTTPStatus.OK, photos.MANIFEST, "application/manifest+json", {"Cache-Control": "no-cache"})
                return True
            if path == "/photos/sw.js":
                self._send(HTTPStatus.OK, photos.SW_JS, "text/javascript; charset=utf-8", {
                    "Cache-Control": "no-cache",
                    "Service-Worker-Allowed": "/photos/",
                })
                return True
            if path == "/photos/icon-192.png":
                self._send(HTTPStatus.OK, photos.icon_png(192), "image/png", {"Cache-Control": "public, max-age=86400"})
                return True
            if path == "/photos/icon-512.png":
                self._send(HTTPStatus.OK, photos.icon_png(512), "image/png", {"Cache-Control": "public, max-age=86400"})
                return True
            return False

        def do_POST(self):  # noqa: N802
            parts = self._parts()
            if self.path.split("?", 1)[0] == "/photos/share":
                # The installed app's service worker normally catches this. If it does not,
                # drop the body. There is no bearer token on a system share.
                if self._query_token():
                    self._close_if_body()
                    self._send(HTTPStatus.UNAUTHORIZED, {"error": "query token not allowed"})
                    return
                if not self._discard(photos.MAX_PHOTO_REQUEST):
                    return
                self._send(HTTPStatus.OK, photos.SHARE_HTML, "text/html; charset=utf-8", photos.PAGE_HEADERS)
                return
            if parts == ["v1", "heartbeat"]:
                if not self._auth(config.upload_token):
                    return
                body = self._read_body(MAX_HEARTBEAT_BYTES)
                if body is None:
                    return
                status, problem = parse_heartbeat(body)
                if problem:
                    return self._send(HTTPStatus.BAD_REQUEST, {"error": problem})
                append_jsonl_capped(store.state / "heartbeats.jsonl",
                                    {**status, "received_at": time.time()}, HEARTBEAT_KEEP)
                reply = {"ok": True}
                update = updates.latest(config.releases)
                if update and type(status.get("app_code")) is int and 0 < status["app_code"] < update["version_code"]:
                    reply["update"] = update
                return self._send(HTTPStatus.OK, reply)
            if len(parts) == 4 and parts[:2] == ["v1", "batches"] and parts[3] == "commit":
                if not self._auth(config.upload_token):
                    return
                return self._commit(parts[2])
            if parts == ["v1", "photos"]:
                return self._post_photos()
            self._close_if_body()
            self._send(HTTPStatus.NOT_FOUND, {"error": "not found"})

        def _post_photos(self):
            # Bearer only. A query token would be stored in the public proxy log.
            if self._query_token():
                self._close_if_body()
                return self._send(HTTPStatus.UNAUTHORIZED, {"error": "query token not allowed"})
            if not self._auth(config.upload_token):
                return
            body = self._read_body(photos.MAX_PHOTO_REQUEST)
            if body is None:
                return
            try:
                fields, files = photos.parse_multipart(self.headers.get("Content-Type", ""), body)
            except ValueError:
                return self._send(HTTPStatus.BAD_REQUEST, {"error": "expected multipart"})
            if not files:
                return self._send(HTTPStatus.BAD_REQUEST, {"error": "no image"})
            if len(files) > photos.MAX_PHOTOS_PER_REQUEST:
                return self._send(HTTPStatus.BAD_REQUEST, {"error": "too many"})
            if any(len(data) > photos.MAX_PHOTO_BYTES for _, data in files):
                return self._send(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "too large"})
            note = fields.get("note", "").replace("\x00", "").strip()
            if len(note) > photos.MAX_NOTE:
                return self._send(HTTPStatus.BAD_REQUEST, {"error": "note too long"})
            taken = None
            raw_taken = fields.get("taken_at", "").strip()
            if raw_taken:
                try:
                    taken = photos.parse_client_time(raw_taken, config.processor.tz)
                except ValueError:
                    return self._send(HTTPStatus.BAD_REQUEST, {"error": "bad taken_at"})
            results = [
                photos.add_photo(store, data, original_name=name, note=note, taken_at=taken, tz=config.processor.tz)
                for name, data in files
            ]
            if any(item.get("ok") for item in results):
                return self._send(HTTPStatus.OK, {"ok": True, "photos": results})
            if any(item.get("error") == "disk full" for item in results):
                return self._send(HTTPStatus.INSUFFICIENT_STORAGE, {"error": "disk full", "photos": results})
            return self._send(HTTPStatus.BAD_REQUEST, {"error": "not stored", "photos": results})

        def _commit(self, batch: str):
            if not BATCH_RE.match(batch):
                if not self._discard(MAX_SMALL_BODY):
                    return
                return self._send(HTTPStatus.BAD_REQUEST, {"error": "bad batch"})
            body = self._read_body(MAX_SMALL_BODY)
            if body is None:
                return
            final = store.batches / batch
            try:
                manifest = json.loads(body)
                files = manifest["files"]
                if not isinstance(files, list) or not files or not all(
                        isinstance(f, dict) and isinstance(f.get("name"), str) and
                        f["name"] != "manifest.json" and FILE_RE.fullmatch(f["name"]) for f in files):
                    raise ValueError
            except (ValueError, KeyError, TypeError):
                return self._send(HTTPStatus.BAD_REQUEST, {"error": "bad manifest"})
            if final.exists():
                # An acknowledgement can let the phone delete its last local copy.
                try:
                    previous = json.loads((final / "manifest.json").read_bytes())
                except (OSError, ValueError):
                    previous = None
                if previous != manifest:
                    return self._send(HTTPStatus.CONFLICT, {"error": "batch manifest differs"})
                return self._send(HTTPStatus.OK, {"ok": True, "already": "committed"})
            incoming = store.incoming / batch
            missing = []
            for entry in files:
                name = entry["name"]
                path = incoming / name
                if (not path.is_file() or path.stat().st_size != entry.get("bytes")
                        or sha256_file(path) != entry.get("sha256")):
                    missing.append(name)
            if missing:
                return self._send(HTTPStatus.CONFLICT, {"error": "files missing or different", "files": missing})
            write_json_atomic(incoming / "manifest.json", manifest)
            store.batches.mkdir(parents=True, exist_ok=True)
            os.replace(incoming, final)
            if config.worker:
                config.worker.poke()
            self._send(HTTPStatus.OK, {"ok": True, "files": len(files)})

    return Handler


def main(argv: Optional[list[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="LifeRecord server")
    parser.add_argument("--data", default=os.environ.get("LIFERECORD_DATA", defaults.DATA))
    parser.add_argument("--host", default=os.environ.get("LIFERECORD_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("LIFERECORD_PORT", "8787")))
    parser.add_argument("--tz", default=os.environ.get("LIFERECORD_TZ", "Asia/Shanghai"))
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    upload_token = os.environ.get("LIFERECORD_UPLOAD_TOKEN", "")
    read_token = os.environ.get("LIFERECORD_READ_TOKEN", "")
    if len(upload_token) < 24 or len(read_token) < 24 or upload_token == read_token:
        raise SystemExit("set LIFERECORD_UPLOAD_TOKEN and LIFERECORD_READ_TOKEN: two different values, 24+ characters")

    store = Store(Path(args.data).resolve())
    store.ensure()
    cleanup_incoming(store)
    photos.cleanup_photo_parts(store)
    trim_jsonl(store.state / "heartbeats.jsonl", HEARTBEAT_KEEP)
    from . import vad as vad_module
    backend = os.environ.get("LIFERECORD_ASR_BACKEND", DEFAULT_ASR_BACKEND)
    if backend == "sensevoice":
        from . import local_asr
        # Local and unmetered: whole files go in one at a time, no grouping or request spacing.
        processor = Processor(store, args.tz, local_asr.from_env(), None)
        processor.spacing_s = 0
        log.info("transcribing on this server with SenseVoice")
    elif backend == "windows":
        # Leave committed AAC in the normal archive until the transcription worker delivers
        # the matching transcript. Event processing and retention stay local.
        processor = Processor(store, args.tz)
        log.info("waiting for Windows Qwen transcripts")
    elif backend == "api":
        transcriber = make_transcriber(AsrConfig.from_env())
        if transcriber is None:
            log.warning("LIFERECORD_ASR_BASE_URL not set: audio is stored but not transcribed")
        processor = Processor(store, args.tz, transcriber, vad_module.load() if transcriber else None)
    else:
        raise SystemExit("LIFERECORD_ASR_BACKEND must be api, sensevoice or windows")
    worker = BackgroundWorker(processor)
    worker.start()
    server = ThreadingHTTPServer((args.host, args.port), make_handler(Config(store, upload_token, read_token, processor, worker)))
    log.info("listening on %s:%s, data in %s", args.host, args.port, store.root)
    server.serve_forever()


if __name__ == "__main__":
    main()
