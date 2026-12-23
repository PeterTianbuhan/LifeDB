"""Photos dropped in from a phone or laptop, beside the audio timeline.

photos/<YYYY-MM-DD>/<sha256>.<ext>     the image, named by its hash so a repeat upload is one file
photos/<YYYY-MM-DD>/<sha256>.json      sidecar LifeDB can walk later
photos/index.json                      sha256 -> sidecar fields, for dedupe and fetch-by-id
photos/.tmp/                           part files from an upload that died; removed after a day

The upload token is required, and only as Authorization: Bearer. A ?token= on this
upload would end up in the Funnel access log. Reading uses the read token.

The phone page is an installable app. Sharing a picture to it is a browser POST
that cannot set Authorization, so the service worker holds the files on the phone
and the page uploads them with the saved token.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import struct
import tempfile
import threading
import time
import urllib.parse
import zlib
from datetime import datetime
from pathlib import Path
from typing import Optional

from .store import read_json, write_json_atomic

MAX_PHOTO_BYTES = 20 * 1024 * 1024
MAX_PHOTOS_PER_REQUEST = 8
MAX_PHOTO_REQUEST = MAX_PHOTOS_PER_REQUEST * MAX_PHOTO_BYTES + 256 * 1024
MAX_PHOTOS = 5000
MAX_PHOTO_STORE_BYTES = 2 * 1024 * 1024 * 1024
MAX_NOTE = 500
PART_KEEP_S = 24 * 3600

ID_RE = re.compile(r"^[0-9a-f]{64}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_EXTS = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp", "heic": "image/heic"}
_HEIF_BRANDS = {b"heic", b"heix", b"hevc", b"hevx", b"heif", b"mif1", b"msf1"}
_lock = threading.Lock()

PAGE_HEADERS = {
    # worker-src and manifest-src are the service worker and the install manifest.
    # Everything else stays inline; there is no third-party script or style.
    "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; worker-src 'self'; "
                               "style-src 'unsafe-inline'; connect-src 'self'; manifest-src 'self'; "
                               "img-src 'self'; base-uri 'none'; form-action 'self'",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
}

MANIFEST = json.dumps({
    "name": "生活记录",
    "short_name": "生活记录",
    "start_url": "/photos/",
    "scope": "/photos/",
    "display": "standalone",
    "background_color": "#141414",
    "theme_color": "#141414",
    "icons": [
        {"src": "/photos/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
        {"src": "/photos/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
        {"src": "/photos/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
    ],
    "share_target": {
        "action": "/photos/share",
        "method": "POST",
        "enctype": "multipart/form-data",
        "params": {
            "title": "title",
            "text": "text",
            "files": [{
                "name": "file",
                "accept": ["image/*", ".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif"],
            }],
        },
    },
}, ensure_ascii=False)

# The share POST cannot carry Authorization. Hold the files here, then the page uploads them.
SW_JS = """self.addEventListener("install", function (event) {
  event.waitUntil(self.skipWaiting());
});
self.addEventListener("activate", function (event) {
  event.waitUntil(self.clients.claim());
});
self.addEventListener("fetch", function (event) {
  var url = new URL(event.request.url);
  if (event.request.method !== "POST" || url.pathname !== "/photos/share") return;
  event.respondWith(event.request.formData().then(function (form) {
    var incoming = form.getAll("file").filter(function (file) {
      return file && typeof file.size === "number" && file.size > 0;
    });
    var note = String(form.get("text") || form.get("title") || "").trim();
    return caches.open("liferecord-share").then(function (cache) {
      return cache.keys().then(function (keys) {
        return Promise.all(keys.map(function (key) { return cache.delete(key); }));
      }).then(function () {
        var meta = { note: note, files: [] };
        var chain = Promise.resolve();
        incoming.forEach(function (file, index) {
          var id = String(index);
          meta.files.push({
            id: id,
            name: file.name || ("photo-" + id + ".jpg"),
            type: file.type || "image/jpeg"
          });
          chain = chain.then(function () {
            return cache.put(new URL("/photos/inbox/" + id, self.location.origin), new Response(file));
          });
        });
        return chain.then(function () {
          return cache.put(new URL("/photos/inbox/meta", self.location.origin), new Response(JSON.stringify(meta), {
            headers: { "Content-Type": "application/json" }
          }));
        });
      });
    }).then(function () {
      return Response.redirect(new URL("/photos/", self.location.origin).href, 303);
    });
  }).catch(function () {
    return Response.redirect(new URL("/photos/", self.location.origin).href, 303);
  }));
});
"""

SHARE_HTML = """<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>生活记录</title>
</head>
<body>
<p>请从主屏幕打开「生活记录」，填一次上传口令，然后再从相册分享。这次没有保存照片。</p>
</body>
</html>
"""

PAGE_HTML = """<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer">
<meta name="theme-color" content="#141414">
<meta name="mobile-web-app-capable" content="yes">
<link rel="manifest" href="/photos/manifest.webmanifest">
<link rel="icon" href="/photos/icon-192.png">
<link rel="apple-touch-icon" href="/photos/icon-192.png">
<title>生活记录</title>
<style>
  body { font: 17px/1.45 system-ui, sans-serif; margin: 0; background: #141414; color: #f4f1ea; }
  main { max-width: 32rem; margin: 0 auto; padding: 1.25rem 1.1rem 3rem; }
  h1 { font-size: 1.45rem; font-weight: 650; margin: 0 0 .4rem; }
  p { color: #b7b2a8; margin: 0; }
  label { display: block; }
  textarea, input[type="password"] {
    font: inherit; width: 100%; box-sizing: border-box; margin-top: .35rem;
    padding: .75rem; border-radius: .7rem; border: 1px solid #3a3a3a; background: #1e1e1e; color: inherit;
  }
  .go, .quiet {
    display: block; text-align: center; margin-top: .8rem; padding: 1rem; border-radius: .8rem;
    font-weight: 650; text-decoration: none;
  }
  .go { background: #f3efe6; color: #161616; font-size: 1.15rem; }
  .quiet { background: transparent; color: #f4f1ea; border: 1px solid #3a3a3a; }
  .clip { position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px; overflow: hidden; clip: rect(0 0 0 0); border: 0; }
  #note { min-height: 2.6rem; margin-top: 1rem; }
  #out { white-space: pre-wrap; margin-top: 1rem; }
  #saved { color: #b7b2a8; margin-top: 1.2rem; }
  #changeToken {
    font: inherit; width: auto; margin-left: .4rem; padding: .15rem .55rem;
    border-radius: .45rem; border: 1px solid #555; background: transparent; color: inherit;
  }
</style>
</head>
<body>
<main>
  <h1>生活记录</h1>
  <p>拍完饭，在分享里选「生活记录」。也可以在这里直接拍。</p>
  <textarea id="note" maxlength="500" placeholder="备注，比如午饭（可选）"></textarea>
  <label class="go" for="camera">拍照</label>
  <input id="camera" class="clip" type="file" accept="image/*" capture="environment">
  <label class="quiet" for="files">从相册选</label>
  <input id="files" class="clip" type="file" accept="image/*,.heic,.heif,.jpg,.jpeg,.png,.webp" multiple>
  <p id="saved" hidden>口令已在这台手机上。<button id="changeToken" type="button">更换</button></p>
  <div id="tokenBlock">
    <label for="token">上传口令（只需填一次）</label>
    <input id="token" type="password" autocomplete="current-password" spellcheck="false">
  </div>
  <div id="out"></div>
</main>
<script>
(function () {
  var KEY = "liferecordUploadToken";
  var CACHE = "liferecord-share";
  var tokenInput = document.getElementById("token");
  var noteInput = document.getElementById("note");
  var out = document.getElementById("out");
  var tokenBlock = document.getElementById("tokenBlock");
  var saved = document.getElementById("saved");
  var pending = [];
  var busy = false;
  function token() { return tokenInput.value.trim(); }
  function remember() {
    localStorage.setItem(KEY, token());
    var has = token().length > 0;
    tokenBlock.hidden = has;
    saved.hidden = !has;
  }
  tokenInput.value = localStorage.getItem(KEY) || "";
  remember();
  tokenInput.addEventListener("change", function () { remember(); pump(); });
  document.getElementById("changeToken").addEventListener("click", function () {
    tokenBlock.hidden = false;
    saved.hidden = true;
    tokenInput.focus();
  });
  if ("serviceWorker" in navigator) navigator.serviceWorker.register("/photos/sw.js");
  var why = { "not an image": "不是 jpeg、png、heic 或 webp", "too large": "太大", "disk full": "空间满了" };
  function line(photo) {
    if (!photo.ok) return (photo.name || "照片") + "：" + (why[photo.error] || "失败");
    return (photo.duplicate ? "已有 " : "已保存 ") + (photo.date || "") + " " + String(photo.id || "").slice(0, 12);
  }
  function postOne(file) {
    var body = new FormData();
    var note = noteInput.value.trim();
    if (note) body.append("note", note);
    body.append("file", file, file.name || "photo.jpg");
    return fetch("/v1/photos", {
      method: "POST",
      headers: { "Authorization": "Bearer " + token() },
      body: body
    }).then(function (res) {
      return res.text().then(function (text) { return { status: res.status, text: text }; });
    });
  }
  function pump() {
    if (busy || !pending.length) return;
    if (!token()) { out.textContent = "先填上传口令。填好后，这些照片会自动上传。"; return; }
    busy = true;
    var lines = [];
    var total = pending.length;
    var done = 0;
    function next() {
      if (!pending.length) {
        busy = false;
        out.textContent = lines.join(String.fromCharCode(10));
        clearInbox();
        return;
      }
      out.textContent = "正在上传 " + (done + 1) + " / " + total;
      postOne(pending[0]).then(function (res) {
        if (res.status === 401) { busy = false; out.textContent = "口令不对。"; return; }
        if (res.status === 413) { busy = false; pending = []; out.textContent = "照片太大。"; return; }
        if (res.status === 507) { busy = false; out.textContent = "服务器空间满了。"; return; }
        var data = null;
        try { data = JSON.parse(res.text); } catch (e) { data = null; }
        if (!data || !data.photos) { busy = false; out.textContent = "没有上传成功（" + res.status + "）。"; return; }
        for (var i = 0; i < data.photos.length; i++) lines.push(line(data.photos[i]));
        pending.shift();
        done += 1;
        next();
      }).catch(function () { busy = false; out.textContent = "连不上服务器。"; });
    }
    next();
  }
  function addFiles(list) {
    for (var i = 0; i < list.length; i++) if (list[i]) pending.push(list[i]);
    pump();
  }
  function onPick(event) {
    addFiles(event.target.files);
    event.target.value = "";
  }
  document.getElementById("camera").addEventListener("change", onPick);
  document.getElementById("files").addEventListener("change", onPick);
  function clearInbox() {
    if (!window.caches) return;
    caches.open(CACHE).then(function (cache) {
      return cache.keys().then(function (keys) {
        return Promise.all(keys.map(function (key) { return cache.delete(key); }));
      });
    }).catch(function () {});
  }
  function loadInbox() {
    if (!window.caches) return;
    caches.open(CACHE).then(function (cache) {
      return cache.match("/photos/inbox/meta").then(function (metaRes) {
        if (!metaRes) return;
        return metaRes.json().then(function (meta) {
          if (meta.note && !noteInput.value.trim()) noteInput.value = meta.note;
          return Promise.all((meta.files || []).map(function (item) {
            return cache.match("/photos/inbox/" + item.id).then(function (res) {
              if (!res) return null;
              return res.blob().then(function (blob) {
                return new File([blob], item.name || "photo.jpg", { type: item.type || blob.type || "image/jpeg" });
              });
            });
          })).then(function (files) { addFiles(files); });
        });
      });
    }).catch(function () {});
  }
  loadInbox();
})();
</script>
</body>
</html>
"""


_ICON_CACHE: dict[int, bytes] = {}


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)


def icon_png(size: int) -> bytes:
    """A flat circle, drawn once. Chrome wants a 192 and a 512 PNG to install the page."""
    cached = _ICON_CACHE.get(size)
    if cached is not None:
        return cached
    center = (size - 1) / 2
    outer = (size * 0.34) ** 2
    inner = (size * 0.11) ** 2
    dark = b"\x14\x14\x14\xff"
    cream = b"\xf3\xef\xe6\xff"
    raw = bytearray()
    for y in range(size):
        raw.append(0)
        dy = (y - center) ** 2
        for x in range(size):
            distance = (x - center) ** 2 + dy
            raw += dark if distance <= inner or distance > outer else cream
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + _png_chunk(b"IEND", b"")
    _ICON_CACHE[size] = png
    return png


def sniff(data: bytes) -> Optional[str]:
    """File extension for a jpeg, png, webp, or heic body. None if it is not one of those."""
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if len(data) >= 12 and data[4:8] == b"ftyp" and data[8:12] in _HEIF_BRANDS:
        return "heic"
    return None


def content_type_for(ext: str) -> str:
    return _EXTS.get(ext, "application/octet-stream")


def _order(tiff: bytes) -> Optional[str]:
    if tiff[:2] == b"II":
        return "little"
    if tiff[:2] == b"MM":
        return "big"
    return None


def _ascii_at(tiff: bytes, order: str, count: int, raw: bytes) -> Optional[str]:
    if count <= 0 or count > 64:
        return None
    if count <= 4:
        data = raw[:count]
    else:
        offset = int.from_bytes(raw, order)
        if offset < 0 or offset + count > len(tiff):
            return None
        data = tiff[offset:offset + count]
    return data.split(b"\x00", 1)[0].decode("ascii", "replace")


def _exif_datetime(tiff: bytes) -> Optional[datetime]:
    """DateTimeOriginal from a TIFF block, or None. EXIF has no timezone."""
    order = _order(tiff)
    if order is None or len(tiff) < 8 or int.from_bytes(tiff[2:4], order) != 42:
        return None

    def entries(offset: int):
        if offset < 0 or offset + 2 > len(tiff):
            return []
        count = int.from_bytes(tiff[offset:offset + 2], order)
        if count > 64 or offset + 2 + count * 12 > len(tiff):
            return []
        found = []
        pos = offset + 2
        for _ in range(count):
            tag = int.from_bytes(tiff[pos:pos + 2], order)
            kind = int.from_bytes(tiff[pos + 2:pos + 4], order)
            count_ = int.from_bytes(tiff[pos + 4:pos + 8], order)
            raw = tiff[pos + 8:pos + 12]
            found.append((tag, kind, count_, raw))
            pos += 12
        return found

    exif_at = None
    for tag, kind, count, raw in entries(int.from_bytes(tiff[4:8], order)):
        if tag == 0x8769 and kind == 4 and count == 1:
            exif_at = int.from_bytes(raw, order)
    if exif_at is None:
        return None
    text = None
    for tag, kind, count, raw in entries(exif_at):
        if tag == 0x9003 and kind == 2:  # DateTimeOriginal
            text = _ascii_at(tiff, order, count, raw)
    if not text:
        return None
    try:
        parsed = datetime.strptime(text.strip(), "%Y:%m:%d %H:%M:%S")
    except ValueError:
        return None
    if not 1990 <= parsed.year <= 2100:
        return None
    return parsed


def _tiff_after_exif_header(data: bytes) -> Optional[bytes]:
    """JPEG APP1, WebP, and HEIC all carry the ASCII marker Exif then a TIFF block."""
    marker = b"Exif\x00\x00"
    start = 0
    while True:
        found = data.find(marker, start)
        if found < 0:
            return None
        tiff = data[found + len(marker):found + len(marker) + 65536]
        if _order(tiff) is not None and len(tiff) >= 8:
            return tiff
        start = found + 1


def _png_exif(data: bytes) -> Optional[bytes]:
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return None
    pos = 8
    while pos + 8 <= len(data):
        length = int.from_bytes(data[pos:pos + 4], "big")
        kind = data[pos + 4:pos + 8]
        if length < 0 or pos + 12 + length > len(data):
            return None
        if kind == b"eXIf":
            return data[pos + 8:pos + 8 + length]
        if kind == b"IEND":
            return None
        pos += 12 + length
    return None


def exif_taken_at(data: bytes) -> Optional[datetime]:
    tiff = _png_exif(data) or _tiff_after_exif_header(data)
    if tiff is None:
        return None
    return _exif_datetime(tiff)


def safe_name(name: str) -> str:
    base = name.replace("\\", "/").split("/")[-1].strip()
    base = re.sub(r"[\r\n\x00]", "", base)[:120]
    return base or "photo"


def parse_client_time(value: str, tz) -> datetime:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        parsed = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz)
    parsed = parsed.astimezone(tz)
    if not 1990 <= parsed.year <= 2100:
        raise ValueError("year out of range")
    return parsed


def _filename(disposition: str) -> str:
    starred = re.search(r"filename\*=(?:UTF-8|utf-8)''([^;]+)", disposition)
    if starred:
        return urllib.parse.unquote(starred.group(1).strip().strip('"'))
    quoted = re.search(r'filename="([^"]*)"', disposition)
    if quoted:
        return quoted.group(1)
    plain = re.search(r"filename=([^;]+)", disposition)
    if plain:
        return plain.group(1).strip().strip('"')
    return "photo"


def parse_multipart(content_type: str, body: bytes) -> tuple[dict[str, str], list[tuple[str, bytes]]]:
    """Form fields and file parts. Files are (original name, bytes)."""
    match = re.search(r'boundary="?([^";]+)"?', content_type, re.IGNORECASE)
    if match is None or "multipart/form-data" not in content_type.lower():
        raise ValueError("expected multipart")
    boundary = match.group(1).encode("ascii", "replace")
    if not boundary or len(boundary) > 200:
        raise ValueError("bad boundary")
    if body.startswith(b"--" + boundary):
        body = b"\r\n" + body
    chunks = body.split(b"\r\n--" + boundary)
    fields: dict[str, str] = {}
    files: list[tuple[str, bytes]] = []
    for chunk in chunks[1:]:
        if chunk.startswith(b"--"):
            break
        if chunk.startswith(b"\r\n"):
            chunk = chunk[2:]
        # The boundary split already consumed the CRLF that belongs to the delimiter.
        split = chunk.split(b"\r\n\r\n", 1)
        if len(split) != 2:
            continue
        header_text = split[0].decode("utf-8", "replace")
        payload = split[1]
        disposition = ""
        for line in header_text.split("\r\n"):
            if line.lower().startswith("content-disposition:"):
                disposition = line.split(":", 1)[1].strip()
        name_match = re.search(r'(?:^|;)\s*name="([^"]*)"', disposition) or re.search(
            r"(?:^|;)\s*name=([^;]+)", disposition)
        if name_match is None:
            continue
        name = name_match.group(1).strip().strip('"')
        if "filename=" in disposition.lower() or name.lower() in {"file", "files", "photo", "image"}:
            files.append((_filename(disposition), payload))
        else:
            fields[name] = payload.decode("utf-8", "replace")
    return fields, files


def _index_path(store) -> Path:
    return store.photos / "index.json"


def _image_path(store, meta: dict) -> Path:
    return store.photos / meta["date"] / f"{meta['id']}.{meta['ext']}"


def _sidecar_path(store, meta: dict) -> Path:
    return store.photos / meta["date"] / f"{meta['id']}.json"


def load_index(store) -> dict:
    data = read_json(_index_path(store), None)
    if isinstance(data, dict) and isinstance(data.get("items"), dict):
        return data
    return _rebuild_index(store)


def _rebuild_index(store) -> dict:
    items: dict = {}
    root = store.photos
    if root.exists():
        for sidecar in root.glob("*/*.json"):
            meta = read_json(sidecar, None)
            if isinstance(meta, dict) and ID_RE.match(str(meta.get("id", ""))):
                items[meta["id"]] = meta
    data = {"items": items}
    root.mkdir(parents=True, exist_ok=True)
    write_json_atomic(_index_path(store), data)
    return data


def photo_usage(store) -> tuple[int, int]:
    """(image count, image bytes). Sidecars and part files are not the photo."""
    count = 0
    total = 0
    root = store.photos
    if not root.exists():
        return 0, 0
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        relative = path.relative_to(root)
        if any(part.startswith(".") for part in relative.parts):
            continue
        if path.suffix != ".json" and path.suffix[1:] in _EXTS:
            try:
                total += path.stat().st_size
            except OSError:
                continue
            count += 1
    return count, total


def cleanup_photo_parts(store, older_than_s: int = PART_KEEP_S, now: Optional[float] = None) -> None:
    tmp = store.photos / ".tmp"
    if not tmp.exists():
        return
    now = time.time() if now is None else now
    for path in list(tmp.iterdir()):
        try:
            if path.is_file() and now - path.stat().st_mtime > older_than_s:
                path.unlink()
        except OSError:
            continue


def _write_bytes_atomic(store, path: Path, data: bytes) -> None:
    # Same directory tree as the final file, so replace stays on one filesystem.
    tmp_dir = store.photos / ".tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".part", dir=tmp_dir)
    temp = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _public(meta: dict, *, upload: bool = False, duplicate: bool = False) -> dict:
    item = {
        "id": meta["id"],
        "date": meta["date"],
        "ext": meta["ext"],
        "bytes": meta["bytes"],
        "content_type": meta["content_type"],
        "note": meta["note"],
        "name": meta["name"],
        "taken_at": meta["taken_at"],
        "taken_at_source": meta["taken_at_source"],
        "uploaded_at": meta["uploaded_at"],
    }
    if upload:
        item["ok"] = True
        item["duplicate"] = duplicate
    return item


def add_photo(store, data: bytes, *, original_name: str, note: str, taken_at: Optional[datetime],
              tz, now: Optional[datetime] = None) -> dict:
    """Store one image, or return the existing record when the bytes are already here."""
    name = safe_name(original_name)
    if len(data) > MAX_PHOTO_BYTES:
        return {"ok": False, "error": "too large", "name": name}
    ext = sniff(data)
    if ext is None:
        return {"ok": False, "error": "not an image", "name": name}
    digest = hashlib.sha256(data).hexdigest()
    now = now or datetime.now(tz)
    with _lock:
        index = load_index(store)
        items = index["items"]
        existing = items.get(digest)
        if isinstance(existing, dict) and _image_path(store, existing).is_file():
            return _public(existing, upload=True, duplicate=True)
        count, total = photo_usage(store)
        if count >= MAX_PHOTOS or total + len(data) > MAX_PHOTO_STORE_BYTES:
            return {"ok": False, "error": "disk full", "name": name}
        exif_when = exif_taken_at(data)
        if taken_at is not None:
            when, source = taken_at, "client"
        elif exif_when is not None:
            when, source = exif_when.replace(tzinfo=tz), "exif"
        else:
            when, source = now, "upload"
        when = when.astimezone(tz)
        uploaded = now.astimezone(tz)
        meta = {
            "schema": 1,
            "kind": "photo",
            "id": digest,
            "date": when.strftime("%Y-%m-%d"),
            "ext": ext,
            "bytes": len(data),
            "content_type": content_type_for(ext),
            "note": note,
            "name": name,
            "taken_at": when.isoformat(),
            "taken_at_source": source,
            "uploaded_at": uploaded.isoformat(),
        }
        _write_bytes_atomic(store, _image_path(store, meta), data)
        write_json_atomic(_sidecar_path(store, meta), meta)
        items[digest] = meta
        write_json_atomic(_index_path(store), index)
        return _public(meta, upload=True, duplicate=False)


def list_photos(store, date: Optional[str] = None) -> list[dict]:
    if date is not None and not DATE_RE.match(date):
        raise ValueError("bad date")
    root = store.photos
    sidecars = []
    if root.exists():
        folders = [root / date] if date else [path for path in root.iterdir() if path.is_dir() and DATE_RE.match(path.name)]
        for folder in folders:
            if not folder.exists():
                continue
            sidecars.extend(folder.glob("*.json"))
    photos = []
    for path in sidecars:
        meta = read_json(path, None)
        if not isinstance(meta, dict) or not ID_RE.match(str(meta.get("id", ""))):
            continue
        if not _image_path(store, meta).is_file():
            continue
        photos.append(_public(meta))
    photos.sort(key=lambda item: (item["taken_at"], item["id"]), reverse=True)
    return photos


def photo_file(store, photo_id: str) -> Optional[tuple[Path, str]]:
    if not ID_RE.match(photo_id):
        return None
    with _lock:
        meta = load_index(store)["items"].get(photo_id)
    if not isinstance(meta, dict):
        return None
    if meta.get("ext") not in _EXTS or not DATE_RE.match(str(meta.get("date", ""))):
        return None
    path = _image_path(store, meta)
    if not path.is_file():
        return None
    return path, content_type_for(meta["ext"])
