"""Photo upload: store, dedupe, auth, size cap, listing, and the CLI."""
from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_server  # noqa: E402
from liferecord import cli, photos  # noqa: E402

READ = test_server.READ
UPLOAD = test_server.UPLOAD


def tiny_jpeg(*extra: bytes) -> bytes:
    return b"\xff\xd8\xff" + b"".join(extra) + b"\xff\xd9"


def exif_tiff(when: str = "2026:11:02 15:30:00") -> bytes:
    text = (when + "\x00").encode("ascii")
    exif_ifd = 26
    string_off = 44
    out = bytearray(string_off + len(text))
    out[0:2] = b"II"
    out[2:4] = (42).to_bytes(2, "little")
    out[4:8] = (8).to_bytes(4, "little")
    out[8:10] = (1).to_bytes(2, "little")
    out[10:12] = (0x8769).to_bytes(2, "little")
    out[12:14] = (4).to_bytes(2, "little")
    out[14:18] = (1).to_bytes(4, "little")
    out[18:22] = exif_ifd.to_bytes(4, "little")
    out[26:28] = (1).to_bytes(2, "little")
    out[28:30] = (0x9003).to_bytes(2, "little")
    out[30:32] = (2).to_bytes(2, "little")
    out[32:36] = (len(text)).to_bytes(4, "little")
    out[36:40] = string_off.to_bytes(4, "little")
    out[string_off:] = text
    return bytes(out)


def jpeg_with_exif() -> bytes:
    tiff = exif_tiff()
    payload = b"Exif\x00\x00" + tiff
    return b"\xff\xd8\xff\xe1" + (2 + len(payload)).to_bytes(2, "big") + payload + b"\xff\xd9"


@contextmanager
def environ(**values):
    old = {key: os.environ.get(key) for key in values}
    for key, value in values.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    try:
        yield
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class PhotoTest(unittest.TestCase):
    def setUp(self):
        self.fx = test_server.ServerTest("test_watchdog")
        self.fx.setUp()

    def tearDown(self):
        self.fx.tearDown()

    def upload(self, files, token=UPLOAD, note="", taken_at="", query=""):
        content_type, body = cli._encode_multipart(note, taken_at, files)
        return self.fx.request(
            "POST", "/v1/photos" + query, body, token=token, headers={"Content-Type": content_type})

    def test_upload_dedupe_list_and_fetch(self):
        image = tiny_jpeg(b"\x00lunch")
        status, text = self.upload([("午饭.jpg", image), ("also.png", b"\x89PNG\r\n\x1a\nrest")], note="午饭")
        self.assertEqual(200, status, text)
        saved = json.loads(text)["photos"]
        self.assertEqual(2, len(saved))
        self.assertTrue(all(item["ok"] and not item["duplicate"] for item in saved))
        self.assertEqual("午饭", saved[0]["note"])
        self.assertEqual("午饭.jpg", saved[0]["name"])
        digest = hashlib.sha256(image).hexdigest()
        self.assertEqual(digest, saved[0]["id"])
        folder = self.fx.store.photos / saved[0]["date"]
        self.assertEqual(image, (folder / f"{digest}.jpg").read_bytes())
        sidecar = json.loads((folder / f"{digest}.json").read_text(encoding="utf-8"))
        self.assertEqual("photo", sidecar["kind"])
        self.assertEqual("午饭", sidecar["note"])

        status, text = self.upload([("again.jpg", image)], note="第二次")
        self.assertEqual(200, status, text)
        again = json.loads(text)["photos"][0]
        self.assertTrue(again["duplicate"])
        self.assertEqual(digest, again["id"])
        self.assertEqual("午饭", again["note"], "the first note stays")
        self.assertEqual(1, len(list((self.fx.store.photos / saved[0]["date"]).glob("*.jpg"))))

        status, text = self.fx.request("GET", "/v1/photos", token=READ)
        self.assertEqual(200, status, text)
        listed = json.loads(text)["photos"]
        self.assertEqual({item["id"] for item in saved}, {item["id"] for item in listed})
        status, text = self.fx.request("GET", f"/v1/photos?date={saved[0]['date']}", token=READ)
        self.assertEqual(200, status, text)
        self.assertEqual(saved[0]["date"], json.loads(text)["date"])
        status, raw = self._raw("GET", f"/v1/photos/{digest}", token=READ)
        self.assertEqual(200, status)
        self.assertEqual(image, raw)
        # The boundary's CRLF must not eat bytes off the end of the file.
        crlf = b"\xff\xd8\xff\r\n"
        status, text = self.upload([("crlf.jpg", crlf)])
        self.assertEqual(200, status, text)
        item = json.loads(text)["photos"][0]
        self.assertEqual(crlf, (self.fx.store.photos / item["date"] / f"{item['id']}.jpg").read_bytes())

    def test_auth_rejects_read_token_and_query_token(self):
        image = tiny_jpeg()
        status, text = self.upload([("a.jpg", image)], token=READ)
        self.assertEqual(401, status, text)
        status, text = self.upload([("a.jpg", image)], token="")
        self.assertEqual(401, status, text)
        status, text = self.upload([("a.jpg", image)], query=f"?token={UPLOAD}")
        self.assertEqual(401, status, text)
        self.assertIn("query token", text)
        self.assertNotIn(UPLOAD, text)
        self.assertEqual([], list(self.fx.store.photos.rglob("*.jpg")))
        status, _ = self.upload([("a.jpg", image)])
        self.assertEqual(200, status)
        self.assertEqual(401, self.fx.request("GET", "/v1/photos", token=UPLOAD)[0])
        self.assertEqual(404, self.fx.request("GET", "/v1/photos/" + "ab" * 32, token=READ)[0])

    def test_size_cap_and_disk_cap(self):
        original = photos.MAX_PHOTO_BYTES
        photos.MAX_PHOTO_BYTES = 8
        try:
            status, text = self.upload([("big.jpg", tiny_jpeg(b"0123456789"))])
            self.assertEqual(413, status, text)
            self.assertEqual([], list(self.fx.store.photos.rglob("*.jpg")))
        finally:
            photos.MAX_PHOTO_BYTES = original
        cap = photos.MAX_PHOTO_STORE_BYTES
        photos.MAX_PHOTO_STORE_BYTES = 6
        try:
            status, text = self.upload([("a.jpg", tiny_jpeg())])
            self.assertEqual(200, status, text)
            status, text = self.upload([("b.jpg", tiny_jpeg(b"\x01"))])
            self.assertEqual(507, status, text)
            self.assertEqual(1, len(list(self.fx.store.photos.rglob("*.jpg"))))
        finally:
            photos.MAX_PHOTO_STORE_BYTES = cap

    def test_exif_or_client_time_and_rejects_other_bytes(self):
        when = photos.exif_taken_at(jpeg_with_exif())
        self.assertEqual(datetime(2026, 11, 2, 15, 30), when)
        self.assertEqual("webp", photos.sniff(b"RIFF\x04\x00\x00\x00WEBP"))
        self.assertEqual("heic", photos.sniff(b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00heic"))
        self.assertIsNone(photos.sniff(b"GIF89a"))
        status, text = self.upload([("cam.jpg", jpeg_with_exif())])
        self.assertEqual(200, status, text)
        saved = json.loads(text)["photos"][0]
        self.assertEqual("exif", saved["taken_at_source"])
        self.assertEqual("2026-11-02", saved["date"])
        self.assertTrue(saved["taken_at"].startswith("2026-11-02T15:30:00"))
        status, text = self.upload(
            [("note.jpg", tiny_jpeg(b"\x02"))], taken_at="2026-11-03T08:00:00+08:00")
        self.assertEqual(200, status, text)
        chosen = json.loads(text)["photos"][0]
        self.assertEqual("client", chosen["taken_at_source"])
        self.assertEqual("2026-11-03", chosen["date"])
        status, text = self.fx.request("GET", "/v1/photos?date=2026-11-02", token=READ)
        self.assertEqual(["cam.jpg"], [item["name"] for item in json.loads(text)["photos"]])
        status, text = self.upload([("notes.txt", b"hello")])
        self.assertEqual(400, status, text)
        self.assertFalse((self.fx.store.photos / "2026-11-02").joinpath("notes.txt").exists())

    def test_phone_page_is_an_installable_share_target(self):
        status, page = self.fx.request("GET", "/photos", token="")
        self.assertEqual(200, status, page[:200])
        self.assertIn("localStorage", page)
        self.assertIn('fetch("/v1/photos"', page)
        self.assertIn("Authorization", page)
        self.assertIn('href="/photos/manifest.webmanifest"', page)
        self.assertIn('accept="image/*" capture="environment"', page)
        self.assertIn('serviceWorker.register("/photos/sw.js")', page)
        self.assertNotIn("src=\"http", page)
        self.assertNotIn(UPLOAD, page)
        self.assertNotIn(READ, page)

        status, manifest = self.fx.request("GET", "/photos/manifest.webmanifest", token="")
        self.assertEqual(200, status, manifest[:200])
        data = json.loads(manifest)
        target = data["share_target"]
        self.assertEqual("/photos/", data["start_url"])
        self.assertEqual("/photos/", data["scope"])
        self.assertEqual("standalone", data["display"])
        self.assertEqual("POST", target["method"])
        self.assertEqual("multipart/form-data", target["enctype"])
        self.assertEqual("/photos/share", target["action"])
        self.assertEqual("file", target["params"]["files"][0]["name"])
        self.assertIn("image/*", target["params"]["files"][0]["accept"])

        status, script = self.fx.request("GET", "/photos/sw.js", token="")
        self.assertEqual(200, status, script[:200])
        self.assertIn("fetch", script)
        self.assertIn('url.pathname !== "/photos/share"', script)
        self.assertIn("formData", script)
        self.assertIn("skipWaiting", script)

        status, icon = self._raw("GET", "/photos/icon-192.png", token="")
        self.assertEqual(200, status)
        self.assertTrue(icon.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(192, int.from_bytes(icon[16:20], "big"))
        status, icon = self._raw("GET", "/photos/icon-512.png", token="")
        self.assertEqual(200, status)
        self.assertEqual(512, int.from_bytes(icon[16:20], "big"))

    def test_share_post_without_the_worker_stores_nothing(self):
        content_type, body = cli._encode_multipart("", "", [("meal.jpg", tiny_jpeg())])
        status, text = self.fx.request(
            "POST", "/photos/share", body, token="", headers={"Content-Type": content_type})
        self.assertEqual(200, status, text)
        self.assertIn("没有保存", text)
        self.assertEqual([], list(self.fx.store.photos.rglob("*.jpg")))
        self.assertNotIn(UPLOAD, text)

    def test_cli_put_uses_upload_token_and_lists(self):
        path = Path(self.fx.temp.name) / "shot.jpg"
        path.write_bytes(tiny_jpeg(b"cli"))
        seen = []
        real = cli.open_request

        def spy(request, timeout):
            seen.append(request)
            return real(request, timeout)

        code, out, err = self.invoke(["put", str(path), "--note", "晚饭"], spy=spy)
        self.assertEqual(0, code, err)
        self.assertIn("stored", out)
        self.assertNotIn(UPLOAD, out + err)
        self.assertNotIn(READ, out + err)
        self.assertEqual(1, len(seen))
        self.assertNotIn("token=", seen[0].full_url.lower())
        self.assertNotIn(UPLOAD, seen[0].full_url)
        self.assertEqual("Bearer " + UPLOAD, seen[0].get_header("Authorization"))
        self.assertNotIn("Authorization", seen[0].headers)
        code, out, err = self.invoke(["photos", "--json"])
        self.assertEqual(0, code, err)
        self.assertEqual("晚饭", json.loads(out)["photos"][0]["note"])
        code, out, err = self.invoke(["put", str(path)], token="wrong-upload-token")
        self.assertEqual(cli.EXIT_UNAUTHORIZED, code)
        self.assertEqual("", out)
        self.assertIn("401", err)
        self.assertNotIn("wrong-upload-token", err)

    def invoke(self, argv, token=UPLOAD, spy=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        with environ(LIFERECORD_URL=self.fx.base, LIFERECORD_READ_TOKEN=READ, LIFERECORD_UPLOAD_TOKEN=token):
            with redirect_stdout(stdout), redirect_stderr(stderr):
                if spy is None:
                    code = cli.main(argv)
                else:
                    with patch("liferecord.cli.open_request", spy):
                        code = cli.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def _raw(self, method, path, token):
        import urllib.error
        import urllib.request
        req = urllib.request.Request(self.fx.base + path, method=method)
        req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            with error:
                return error.code, error.read()


if __name__ == "__main__":
    unittest.main()
