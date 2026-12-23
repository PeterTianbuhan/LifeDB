"""End to end: a fake phone uploads one batch, the server verifies it, splits it into hours,
transcribes the audio with a fake transcriber, and serves the hour as Markdown."""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from liferecord.app import Config, make_handler, watchdog  # noqa: E402
from liferecord.asr import clean_transcript  # noqa: E402
from liferecord.battery import samples as battery_samples  # noqa: E402
from liferecord.processor import Processor, adts_duration_ms  # noqa: E402
from liferecord.store import Store, write_json_atomic  # noqa: E402

UPLOAD = "u" * 32
READ = "r" * 32
TZ = ZoneInfo("Asia/Shanghai")


def adts_file(path: Path, frames: int, frequency_index: int = 8) -> None:
    payload = bytes(50)
    length = len(payload) + 7
    header = bytes([0xFF, 0xF1, (1 << 6) | (frequency_index << 2), (1 << 6) | (length >> 11), (length >> 3) & 0xFF,
                    ((length & 7) << 5) | 0x1F, 0xFC])
    path.write_bytes((header + payload) * frames)


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "data")
        self.store.ensure()
        self.heard = []

        def fake_transcribe(path: Path) -> str:
            self.heard.append(path.name)
            return "下午三点在会议室开组会"

        self.processor = Processor(self.store, "Asia/Shanghai", fake_transcribe)
        config = Config(self.store, UPLOAD, READ, self.processor, None)
        self.releases = config.releases = Path(self.temp.name) / "releases"
        handler = make_handler(config)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.temp.cleanup()

    def request(self, method, path, body=b"", token=UPLOAD, headers=None):
        req = urllib.request.Request(self.base + path, data=body if method != "GET" else None, method=method)
        req.add_header("Authorization", f"Bearer {token}")
        for key, value in (headers or {}).items():
            req.add_header(key, value)
        try:
            with urllib.request.urlopen(req) as response:
                return response.status, response.read().decode("utf-8")
        except urllib.error.HTTPError as error:
            with error:
                return error.code, error.read().decode("utf-8")

    def test_audio_scope_and_validation(self):
        url = "/v1/audio?start=2026-11-02T16:00:00"
        self.assertEqual(self.request("GET", url, token=UPLOAD)[0], 401)
        self.assertEqual(self.request("GET", url + "&token=" + READ, token="")[0], 401)
        for header in ("Forwarded", "X-Forwarded-For"):
            self.assertEqual(self.request("GET", url, token=READ, headers={header: "127.0.0.1"})[0], 403)
        for suffix in ("&seconds=61", "&seconds=0", "&seconds=1.5", "&file=foo", "&start=dup"):
            self.assertEqual(self.request("GET", url + suffix, token=READ)[0], 400)
        self.assertEqual(self.request("GET", "/v1/audio?start=2026-02-30T00:00:00", token=READ)[0], 400)
        self.assertEqual(self.request("GET", url, token=READ)[0], 404)

    @unittest.skipUnless(shutil.which("ffmpeg"), "requires ffmpeg")
    def test_audio_across_batches_and_gap(self):
        start = int(datetime(2026, 11, 2, 16, tzinfo=TZ).timestamp() * 1000)
        batch = self.store.batches / "20261102T080100Z-abc123"
        batch.mkdir()
        for directory, offset, hz in [(batch, -500, 440), (self.store.kept_audio, 1500, 880)]:
            subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                            f"sine=frequency={hz}:duration=1:sample_rate=48000", "-f", "adts",
                            str(directory / f"a-{start + offset}.aac")], check=True)
        url = self.base + "/v1/audio?start=2026-11-02T16:00:00&seconds=2"
        request = urllib.request.Request(url, headers={"Authorization": "Bearer " + READ})
        with urllib.request.urlopen(request, timeout=15) as response:
            self.assertEqual(response.headers["Content-Type"], "audio/mpeg")
            self.assertIn("no-store", response.headers["Cache-Control"])
            self.assertEqual(response.headers["X-Audio-Start-Ms"], str(start))
            (left, right), = json.loads(response.headers["X-Audio-Gaps-Ms"])
            self.assertTrue(490 <= left < 560)
            self.assertEqual(right, 1500)
            pcm = subprocess.run(["ffmpeg", "-v", "error", "-f", "mp3", "-i", "pipe:0",
                                  "-f", "s16le", "pipe:1"], input=response.read(),
                                 capture_output=True, check=True).stdout
        # Allow for the MP3 encoder delay. Silence must stay between the two tones.
        samples = memoryview(pcm).cast("h")
        self.assertTrue(32000 <= len(samples) <= 34560)
        def crossings(ms):
            chunk = samples[ms * 16:(ms + 250) * 16]
            return sum(a < 0 <= b for a, b in zip(chunk, chunk[1:]))
        self.assertAlmostEqual(crossings(150), 110, delta=3)
        self.assertEqual(crossings(900), 0)
        self.assertAlmostEqual(crossings(1700), 220, delta=3)
        self.assertFalse(self.heard)

    def make_batch(self, hour_start: datetime) -> tuple[str, Path]:
        t0 = int(hour_start.timestamp() * 1000)
        batch_id = "20261102T080100Z-abc123"
        directory = Path(self.temp.name) / "phone" / batch_id
        directory.mkdir(parents=True)
        events = [
            {"type": "service_start", "t": t0, "restarted": False, "microphone": True, "location": True},
            {"type": "location", "t": t0 + 60_000, "lat": 35.99150, "lon": 110.30580, "acc": 12, "reason": "start"},
            {"type": "location", "t": t0 + 20 * 60_000, "lat": 35.99151, "lon": 110.30581, "acc": 15, "reason": "passive"},
            {"type": "location", "t": t0 + 40 * 60_000, "lat": 35.98600, "lon": 110.31000, "acc": 10, "reason": "settled"},
            {"type": "steps", "t": t0 + 5 * 60_000, "total": 10_000},
            {"type": "steps", "t": t0 + 55 * 60_000, "total": 11_200},
            {"type": "screen", "t": t0 + 10 * 60_000, "state": "on"},
            {"type": "screen", "t": t0 + 16 * 60_000, "state": "off"},
            {"type": "battery", "t": t0 + 1000, "percent": 80, "charging": False},
            {"type": "battery", "t": t0 + 59 * 60_000, "percent": 77, "charging": False},
            {"type": "mark", "t": t0 + 30 * 60_000},
            {"type": "payment_notice", "t": t0 + 12 * 60_000, "app": "微信支付", "package": "com.tencent.mm",
             "title": "微信支付", "text": "微信支付凭证 已支付¥32.00 美团外卖"},
            {"type": "payment_notice", "t": t0 + 45 * 60_000, "app": "短信", "package": "com.hihonor.mms",
             "title": "95555", "text": "【招商银行】您账户1234于11月02日15:45退款人民币1,200.50元"},
        ]
        events += [{"type": "motion", "t": t0 + m * 60_000, "std": 2.5 if 30 <= m < 38 else 0.1, "n": 600} for m in range(60)]
        events += [{"type": "sound", "t": t0 + m * 60_000, "kept": 0.5 if m == 30 else 0.0, "floor_db": -55.0} for m in range(60)]
        hour_index = int(t0 / 3_600_000)
        (directory / f"events-{hour_index}.jsonl").write_text(
            "".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
        adts_file(directory / f"a-{t0 + 29 * 60_000}.aac", frames=200)  # 12.8 s
        adts_file(directory / f"a-{t0 + 50 * 60_000}.aac", frames=5)  # 0.32 s, skipped as too short
        manifest = {"batch": batch_id, "files": [
            {"name": f.name, "bytes": f.stat().st_size, "sha256": sha(f)} for f in sorted(directory.iterdir())]}
        (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        return batch_id, directory

    def upload(self, batch_id: str, directory: Path) -> tuple[int, str]:
        manifest = json.loads((directory / "manifest.json").read_text())
        for entry in manifest["files"]:
            status, _ = self.request("PUT", f"/v1/batches/{batch_id}/files/{entry['name']}",
                                     (directory / entry["name"]).read_bytes(), headers={"X-Sha256": entry["sha256"]})
            self.assertEqual(200, status)
        return self.request("POST", f"/v1/batches/{batch_id}/commit", (directory / "manifest.json").read_bytes())

    def test_full_flow(self):
        hour = datetime(2026, 11, 2, 15, 0, tzinfo=TZ)
        batch_id, directory = self.make_batch(hour)

        status, body = self.upload(batch_id, directory)
        self.assertEqual(200, status, body)
        self.assertTrue((self.store.batches / batch_id / "manifest.json").exists())
        # committing again is harmless (phone retries after a lost response)
        self.assertEqual(200, self.request("POST", f"/v1/batches/{batch_id}/commit",
                                           (directory / "manifest.json").read_bytes())[0])

        self.processor.run_once()
        self.assertEqual(1, len(self.heard), "only the long audio segment is transcribed")
        self.processor.run_once()
        self.assertEqual(1, len(self.heard), "nothing is transcribed twice")

        write_json_atomic(self.store.places_file, [{"name": "测试地点", "lat": 35.9915, "lon": 110.3058, "radius_m": 120}])
        status, markdown = self.request("GET", "/v1/hours/2026-11-02/15", token=READ)
        self.assertEqual(200, status)
        print("\n" + markdown)
        self.assertIn("在测试地点", markdown)
        self.assertIn("步数约 1200", markdown)
        self.assertIn("屏幕亮了 1 次，共约 6 分钟", markdown)
        self.assertIn("15:29 下午三点在会议室开组会", markdown)
        self.assertIn("你标记的时刻", markdown)
        self.assertIn("电量 80% → 77%", markdown)
        self.assertIn("- 15:12 微信支付 支出 ¥32.00：微信支付凭证 已支付¥32.00 美团外卖", markdown)
        self.assertIn("- 15:45 短信 收入 ¥1200.50：", markdown)

        status, _ = self.request("PUT", "/v1/summaries/2026-11-02/15", "15 点在会议室开组会。".encode(), token=READ)
        self.assertEqual(200, status)
        self.assertIn("开组会", self.request("GET", "/v1/summaries/2026-11-02", token=READ)[1])

    def test_rejects_wrong_checksum_and_missing_files(self):
        batch_id, directory = self.make_batch(datetime(2026, 11, 2, 15, 0, tzinfo=TZ))
        name = next(p.name for p in directory.iterdir() if p.suffix == ".jsonl")
        status, _ = self.request("PUT", f"/v1/batches/{batch_id}/files/{name}", b"tampered",
                                 headers={"X-Sha256": sha(directory / name)})
        self.assertEqual(400, status)
        status, body = self.request("POST", f"/v1/batches/{batch_id}/commit", (directory / "manifest.json").read_bytes())
        self.assertEqual(409, status)
        self.assertFalse((self.store.batches / batch_id).exists())

    def test_retry_only_needs_absent_or_damaged_files(self):
        batch, folder = self.make_batch(datetime(2026, 11, 2, 15, tzinfo=TZ))
        body = (folder / "manifest.json").read_bytes()
        manifest = json.loads(body)
        good, damaged, absent = (f["name"] for f in manifest["files"])
        route = f"/v1/batches/{batch}"
        for name in (good, damaged):
            data = (folder / name).read_bytes()
            if name == damaged:
                data = bytes(len(data))
            self.assertEqual(self.request("PUT", route + "/files/" + name, data)[0], 200)

        status, reply = self.request("POST", route + "/commit", body)
        self.assertEqual(status, 409)
        missing = json.loads(reply)["files"]
        self.assertEqual(missing, [damaged, absent])
        for name in missing:
            data = (folder / name).read_bytes()
            self.assertEqual(self.request("PUT", route + "/files/" + name, data)[0], 200)
        self.assertEqual(self.request("POST", route + "/commit", body)[0], 200)

        # A lost acknowledgement is safe to replay, but a reused ID cannot confirm a different batch.
        status, reply = self.request("POST", route + "/commit", body)
        self.assertEqual((status, json.loads(reply)["already"]), (200, "committed"))
        manifest["files"][0]["sha256"] = "0" * 64
        status, reply = self.request("POST", route + "/commit", json.dumps(manifest).encode())
        self.assertEqual(status, 409)
        self.assertNotIn("files", json.loads(reply))
        self.assertEqual(json.loads((self.store.batches / batch / "manifest.json").read_bytes()), json.loads(body))

    def test_phone_update_is_read_only_scoped_to_a_real_apk(self):
        route = "/v1/updates/android"
        self.assertEqual(404, self.request("GET", route)[0])
        self.releases.mkdir()
        apk = b"synthetic apk"
        sha256 = hashlib.sha256(apk).hexdigest()
        meta = {"size": len(apk), "sha256": sha256, "version_name": "2.10.0", "version_code": 21}
        manifest = dict(meta, package="io.github.petertianbuhan.liferecord", extra="private")
        write_json_atomic(self.releases / "latest.json", manifest)
        self.assertEqual(404, self.request("GET", route)[0])
        path = self.releases / (sha256 + ".apk")
        path.write_bytes(apk)
        write_json_atomic(self.releases / "latest.json", dict(manifest, package="org.example.other"))
        self.assertEqual(404, self.request("GET", route)[0])
        write_json_atomic(self.releases / "latest.json", manifest)
        self.assertEqual(meta, json.loads(self.request("GET", route)[1]))
        for token in ("", READ):
            self.assertEqual(401, self.request("GET", route + "?token=" + UPLOAD, token=token)[0])
            self.assertEqual(401, self.request("GET", route + "/" + sha256 + ".apk", token=token)[0])
        self.assertEqual((200, apk.decode()), self.request("GET", route + "/" + sha256 + ".apk"))
        for target in ["/latest.json", "/../latest.json", "/install.json", "/" + "0"*64 + ".apk"]:
            self.assertEqual(404, self.request("GET", route + target)[0])
        for code in (20, 21, 22, None):
            reply = json.loads(self.request("POST", "/v1/heartbeat",
                                            json.dumps({} if code is None else {"app_code": code}).encode())[1])
            self.assertEqual(reply, {"ok": True, "update": meta} if code == 20 else {"ok": True})
        path.write_bytes(b"x" * len(apk))
        self.assertEqual(404, self.request("GET", route + "/" + sha256 + ".apk")[0])
        (self.releases / "latest.json").write_text("{")
        self.assertEqual({"ok": True}, json.loads(self.request("POST", "/v1/heartbeat", b'{"app_code":20}')[1]))

    def test_browser_download_link_expires_and_cannot_read_life_data(self):
        route = "/v1/updates/android/install/"
        key = "k" * 32
        url = route + key + "/liferecord.apk"
        self.releases.mkdir()
        digest = hashlib.sha256(b"apk").hexdigest()
        meta = dict(package="io.github.petertianbuhan.liferecord", size=3, sha256=digest, version_name="2.10.0", version_code=21)
        write_json_atomic(self.releases / "latest.json", meta)
        (self.releases / (digest + ".apk")).write_bytes(b"apk")
        self.assertEqual(404, self.request("GET", url, token="")[0])
        ticket = {"apk": digest, "hash": hashlib.sha256(key.encode()).hexdigest(), "expires": time.time()+60}
        for valid, t in [(True, ticket), (False, dict(ticket, apk="same-name-other-version")),
                         (False, dict(ticket, expires=time.time()-1)), (False, dict(ticket, hash="wrong"))]:
            write_json_atomic(self.releases / "install.json", t)
            code, body = self.request("GET", url, token="")
            self.assertEqual(200 if valid else 404, code)
            self.assertEqual(valid, body == "apk")
        self.assertEqual(401, self.request("GET", "/v1/status", token=key)[0])
        self.assertEqual(401, self.request("GET", "/v1/updates/android", token=key)[0])

    def test_tokens_are_separate(self):
        self.assertEqual(401, self.request("GET", "/v1/status", token=UPLOAD)[0])
        self.assertEqual(401, self.request("POST", "/v1/heartbeat", b"{}", token=READ)[0])
        self.assertEqual(401, self.request("PUT", "/v1/batches/20261102T080100Z-abc123/files/a-1.aac", b"x", token=READ)[0])

    def test_read_token_in_link(self):
        status, _ = self.request("GET", f"/v1/status?token={READ}", token="")
        self.assertEqual(200, status, "a direct loopback link still works for the bot")
        status, _ = self.request("PUT", f"/v1/summaries/2026-11-02/16?token={READ}", "本地".encode(), token="")
        self.assertEqual(200, status)
        status, _ = self.request("GET", f"/v1/status?token={UPLOAD}", token="")
        self.assertEqual(401, status)
        status, _ = self.request("POST", f"/v1/heartbeat?token={UPLOAD}", b"{}", token="")
        self.assertEqual(401, status, "uploads still need the header")

    def test_public_requests_reject_query_token(self):
        forwarded = {"X-Forwarded-For": "203.0.113.5"}
        status, body = self.request("GET", f"/v1/status?token={READ}", token="", headers=forwarded)
        self.assertEqual(401, status, body)
        self.assertIn("query token", body)
        status, _ = self.request("GET", "/v1/status", token=READ, headers=forwarded)
        self.assertEqual(200, status)
        # A valid header does not make a public ?token= link acceptable.
        status, body = self.request("GET", f"/v1/status?token={READ}", token=READ, headers=forwarded)
        self.assertEqual(401, status, body)
        status, _ = self.request("PUT", f"/v1/summaries/2026-11-02/15?token={READ}", b"hi", token="", headers=forwarded)
        self.assertEqual(401, status)
        status, _ = self.request("PUT", "/v1/summaries/2026-11-02/15", b"hi", token=READ, headers=forwarded)
        self.assertEqual(200, status)

    def test_query_token_allows_loopback_and_tailnet_only(self):
        from liferecord.app import query_token_ok
        self.assertTrue(query_token_ok("127.0.0.1", ""))
        self.assertTrue(query_token_ok("::1", ""))
        self.assertTrue(query_token_ok("::ffff:127.0.0.1", ""))
        self.assertTrue(query_token_ok("100.70.1.2", ""))
        self.assertTrue(query_token_ok("fd7a:115c:a1e0::123", ""))
        self.assertFalse(query_token_ok("127.0.0.1", "203.0.113.5"))
        self.assertFalse(query_token_ok("127.0.0.1", 'for=203.0.113.5'))
        self.assertFalse(query_token_ok("8.8.8.8", ""))
        self.assertFalse(query_token_ok("100.128.0.1", ""))
        self.assertFalse(query_token_ok("10.0.0.8", ""))
        self.assertFalse(query_token_ok("fd7a:115c:a1e1::1", ""))

    def test_committed_put_consumes_the_body(self):
        batch = "20261102T080100Z-abc123"
        (self.store.batches / batch).mkdir()
        (self.store.batches / batch / "manifest.json").write_text("{}", encoding="utf-8")
        body = b"hello-audio-body"
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=5)
        try:
            conn.request("PUT", f"/v1/batches/{batch}/files/a-1.aac", body=body, headers={
                "Authorization": f"Bearer {UPLOAD}"})
            response = conn.getresponse()
            self.assertEqual(200, response.status)
            self.assertIn("already", response.read().decode())
            conn.request("GET", "/healthz")
            response = conn.getresponse()
            self.assertEqual(200, response.status)
            self.assertIn("ok", response.read().decode())
        finally:
            conn.close()

    def test_put_without_sha256_is_stored_and_commit_still_checks(self):
        batch = "20261102T080100Z-abc123"
        body = b"abc"
        status, text = self.request("PUT", f"/v1/batches/{batch}/files/a-1.aac", body)
        self.assertEqual(200, status, text)
        self.assertEqual(body, (self.store.incoming / batch / "a-1.aac").read_bytes())
        manifest = {"files": [{"name": "a-1.aac", "bytes": 3, "sha256": "0" * 64}]}
        status, text = self.request("POST", f"/v1/batches/{batch}/commit", json.dumps(manifest).encode())
        self.assertEqual(409, status, text)
        self.assertFalse((self.store.batches / batch).exists())

    def test_concurrent_puts_use_distinct_temp_files(self):
        batch = "20261102T080100Z-abc123"
        name = "a-1.aac"
        body = b"z" * (256 * 1024)
        digest = hashlib.sha256(body).hexdigest()
        errors = []

        def once():
            status, text = self.request("PUT", f"/v1/batches/{batch}/files/{name}", body,
                                        headers={"X-Sha256": digest})
            if status != 200:
                errors.append((status, text))

        threads = [threading.Thread(target=once) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual([], errors)
        self.assertEqual(body, (self.store.incoming / batch / name).read_bytes())
        self.assertEqual([], list((self.store.incoming / batch).glob(".*.part")))

    def test_incoming_batch_and_byte_limits(self):
        import liferecord.app as app
        batches, nbytes = app.MAX_INCOMING_BATCHES, app.MAX_INCOMING_BYTES
        app.MAX_INCOMING_BATCHES = 1
        try:
            (self.store.incoming / "20261102T080100Z-abc123").mkdir()
            status, body = self.request("PUT", "/v1/batches/20261103T080100Z-def456/files/a-1.aac", b"hello")
            self.assertEqual(507, status, body)
            self.assertFalse((self.store.incoming / "20261103T080100Z-def456").exists())
            status, body = self.request("PUT", "/v1/batches/20261102T080100Z-abc123/files/a-1.aac", b"hello")
            self.assertEqual(200, status, body)
        finally:
            app.MAX_INCOMING_BATCHES = batches
        app.MAX_INCOMING_BYTES = 4
        try:
            status, body = self.request("PUT", "/v1/batches/20261104T080100Z-aaaaaa/files/a-2.aac", b"hello")
            self.assertEqual(507, status, body)
            self.assertFalse((self.store.incoming / "20261104T080100Z-aaaaaa" / "a-2.aac").exists())
        finally:
            app.MAX_INCOMING_BYTES = nbytes

    def test_heartbeat_is_validated_and_capped(self):
        import liferecord.app as app
        self.assertEqual(400, self.request("POST", "/v1/heartbeat", b"[]")[0])
        self.assertEqual(400, self.request("POST", "/v1/heartbeat", b"not json")[0])
        self.assertEqual(400, self.request("POST", "/v1/heartbeat", json.dumps({"x": "y" * 2001}).encode())[0])
        self.assertEqual(413, self.request("POST", "/v1/heartbeat", b'{"a":"' + b"x" * 20000 + b'"}')[0])
        self.assertFalse((self.store.state / "heartbeats.jsonl").exists())
        old = app.HEARTBEAT_KEEP
        app.HEARTBEAT_KEEP = 3
        try:
            for i in range(5):
                status, body = self.request("POST", "/v1/heartbeat",
                                            json.dumps({"recording": True, "want_running": True, "n": i}).encode())
                self.assertEqual(200, status, body)
            lines = (self.store.state / "heartbeats.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(3, len(lines))
            self.assertEqual(4, json.loads(lines[-1])["n"])
        finally:
            app.HEARTBEAT_KEEP = old
        verdict = json.loads(self.request("GET", "/v1/status", token=READ)[1])
        self.assertEqual(4, verdict["last"]["n"])

    def test_watchdog_ignores_a_torn_last_line(self):
        path = self.store.state / "heartbeats.jsonl"
        path.write_text(json.dumps({"received_at": 10, "want_running": False, "n": 1}) + "\n{torn", encoding="utf-8")
        verdict = watchdog(self.store, 10)
        self.assertTrue(verdict["ok"])
        self.assertEqual(1, verdict["last"]["n"])

    def test_asr_backend_default_matches_env_example(self):
        from liferecord.app import DEFAULT_ASR_BACKEND
        example = Path(__file__).resolve().parents[1] / "deploy" / "liferecord.env.example"
        self.assertEqual("sensevoice", DEFAULT_ASR_BACKEND)
        self.assertIn(f"LIFERECORD_ASR_BACKEND={DEFAULT_ASR_BACKEND}", example.read_text(encoding="utf-8"))

    def test_rejects_path_tricks(self):
        status, _ = self.request("PUT", "/v1/batches/20261102T080100Z-abc123/files/..%2Fevil.aac", b"x")
        self.assertIn(status, (400, 404))
        status, _ = self.request("PUT", "/v1/batches/evil/files/a-1.aac", b"x")
        self.assertEqual(400, status)

    def test_watchdog(self):
        now = time.time()
        self.assertFalse(watchdog(self.store, now)["ok"])
        beat = {"recording": True, "want_running": True, "microphone_ok": True, "pending_batches": 0}
        self.request("POST", "/v1/heartbeat", json.dumps(beat).encode())
        self.assertTrue(watchdog(self.store)["ok"])
        self.assertEqual("silent", watchdog(self.store, time.time() + 30 * 60)["problem"])
        self.request("POST", "/v1/heartbeat", json.dumps({**beat, "microphone_ok": False}).encode())
        self.assertEqual("microphone", watchdog(self.store)["problem"])
        for quality in ("off", "low", "high"):
            state = {**beat, "microphone_ok": False, "audio_quality": quality}
            self.request("POST", "/v1/heartbeat", json.dumps(state).encode())
            self.assertEqual(quality == "off", watchdog(self.store)["ok"])
        self.request("POST", "/v1/heartbeat", json.dumps({**beat, "recording": False, "want_running": False}).encode())
        verdict = watchdog(self.store, time.time() + 10 * 3600)
        self.assertTrue(verdict["ok"], "stopping on purpose is not an alarm")

    def test_raw_audio_deleted_after_retention_except_marked(self):
        hour = datetime(2026, 11, 2, 15, 0, tzinfo=TZ)
        batch_id, directory = self.make_batch(hour)
        self.assertEqual(200, self.upload(batch_id, directory)[0])
        self.processor.run_once()
        old = time.time() - 25 * 3600
        for speech in self.store.derived.rglob("speech-*.json"):
            os.utime(speech, (old, old))
        self.processor.run_once()
        self.assertEqual([], list(self.store.batches.glob("*/a-*.aac")))
        kept = [p.name for p in self.store.kept_audio.iterdir()]
        t0 = int(hour.timestamp() * 1000)
        self.assertEqual([f"a-{t0 + 29 * 60_000}.aac"], kept, "audio next to the 15:30 mark is kept")

    def test_transcript_cleaning(self):
        prompt = "以下是简体中文的普通话。白鹭，湿地，晨雾，望远镜。"
        noise = {"segments": [
            {"text": "白鹭，湿地，晨雾，望远镜。", "no_speech_prob": 0.1, "avg_logprob": -0.3},
            {"text": "请不吝点赞 订阅 转发 打赏支持明镜与点点栏目", "no_speech_prob": 0.2, "avg_logprob": -0.4},
            {"text": "嗯嗯", "no_speech_prob": 0.9, "avg_logprob": -0.2},
            {"text": "简体中文是简体中文的普通话。", "no_speech_prob": 0.42, "avg_logprob": -0.47},
            {"text": "请勿模仿。", "no_speech_prob": 0.35, "avg_logprob": -0.63},
        ]}
        self.assertEqual([], clean_transcript(noise, prompt))
        speech = {"segments": [
            {"text": "下午三点在会议室开组会，", "no_speech_prob": 0.05, "avg_logprob": -0.2},
            {"text": "记得带电脑。", "no_speech_prob": 0.05, "avg_logprob": -0.3},
        ]}
        self.assertEqual(["下午三点在会议室开组会，", "记得带电脑。"], [x["text"] for x in clean_transcript(speech, prompt)])
        self.assertEqual("你好", clean_transcript({"text": "你好"})[0]["text"])

    def test_battery_samples(self):
        h = 3600_000
        events = [
            {"type": "service_start", "t": 0, "audio_mode": "all"},
            {"type": "screen", "t": 1, "state": "off"},
            {"type": "battery", "t": 10, "percent": 80, "charging": False},
            {"type": "battery", "t": 10 + h, "percent": 79, "charging": False},
            {"type": "screen", "t": 2 * h, "state": "on"},       # screen-on interval is dropped
            {"type": "battery", "t": 3 * h, "percent": 75, "charging": False},
            {"type": "screen", "t": 3 * h + 1, "state": "off"},
            {"type": "battery", "t": 4 * h, "percent": 74, "charging": False},
            {"type": "battery", "t": 6 * h, "percent": 72, "charging": False},
        ]
        got = battery_samples(events)
        self.assertEqual([("all", 1), ("all", 2)], [(s["mode"], s["drop"]) for s in got])

    def test_adts_duration(self):
        path = Path(self.temp.name) / "x.aac"
        adts_file(path, frames=250)
        self.assertEqual(16_000, adts_duration_ms(path))
        adts_file(path, frames=750, frequency_index=3)
        self.assertEqual(16_000, adts_duration_ms(path))
        path.write_bytes(path.read_bytes()[:-1])
        self.assertEqual(749 * 1024 * 1000 // 48000, adts_duration_ms(path))
        adts_file(path, frames=1, frequency_index=15)
        self.assertEqual(0, adts_duration_ms(path))

    def test_quality_change_does_not_charge_previous_mode_for_a_mixed_interval(self):
        events = [
            {"type": "service_start", "t": 0, "audio_quality": "low"},
            {"type": "screen", "t": 1, "state": "off"},
            {"type": "battery", "t": 2, "percent": 90},
            {"type": "audio_change", "t": 3, "audio_quality": "high"},
            {"type": "battery", "t": 4, "percent": 89},
            {"type": "battery", "t": 5, "percent": 88},
        ]
        self.assertEqual(["high"], [s["mode"] for s in battery_samples(events)])

    def _audio_batch(self) -> Path:
        batch = self.store.batches / "20261103T120100Z-abc123"
        batch.mkdir(parents=True)
        start = int(datetime(2026, 11, 3, 20, 0, tzinfo=TZ).timestamp() * 1000)
        audio = batch / f"a-{start}.aac"
        adts_file(audio, frames=20)  # 1.28 s, long enough to transcribe
        return audio

    def _speech_for(self, audio: Path) -> Path:
        start = int(audio.stem[2:])
        date, hour = self.processor.hour_key(start)
        return self.store.derived / date / hour / f"speech-{audio.stem}.json"

    def test_deferred_qwen_validates_audio_and_never_replaces_previous(self):
        from liferecord.home_asr import accept
        audio = self._audio_batch()
        processor = Processor(self.store)
        processor.run_once()
        speech = self._speech_for(audio)
        self.assertFalse(speech.exists())
        self.assertTrue(audio.exists())
        item = {"batch": audio.parent.name, "file": audio.name, "sha256": sha(audio),
                "segments": [{"start_ms": 100, "end_ms": 900, "text": "test"}]}
        for bad in ({"file": "../invalid"}, {"batch": ".."}, {"sha256": "wrong"},
                    {"segments": [{"start_ms": 1200, "end_ms": 2200, "text": "bad"}]},
                    {"segments": item["segments"] * 2}):
            with self.assertRaises(ValueError):
                accept(processor, {**item, **bad})
            self.assertFalse(speech.exists())
        self.assertTrue(accept(processor, item))
        self.assertFalse(accept(processor, {**item, "segments": []}))
        processor.run_once()
        row = json.loads(speech.read_text())
        self.assertEqual(row["text"], "test")
        self.assertEqual(row["segments"][0]["t"], int(audio.stem[2:])+100)
        self.assertTrue(audio.exists())

    def test_young_audio_keeps_being_retried(self):
        audio = self._audio_batch()
        def fail(_path):
            raise RuntimeError("down")
        processor = Processor(self.store, "Asia/Shanghai", fail)
        processor.spacing_s = 0
        for _ in range(3):
            processor.run_once()
        self.assertFalse(self._speech_for(audio).exists())
        counts = json.loads((self.store.state / "audio_failures.json").read_text(encoding="utf-8"))
        self.assertEqual(3, counts[f"{audio.parent.name}/{audio.name}"])

    def test_old_failing_audio_is_marked_then_cleaned(self):
        import liferecord.processor as processor_module
        from liferecord.asr import RateLimited

        audio = self._audio_batch()
        os.utime(audio, (time.time() - 4 * 24 * 3600,) * 2)

        def limited(_path):
            raise RateLimited(30)

        paused = Processor(self.store, "Asia/Shanghai", limited)
        paused.spacing_s = 0
        paused.run_once()
        paused.run_once()
        self.assertFalse((self.store.state / "audio_failures.json").exists())

        def fail(_path):
            raise RuntimeError("bad file")

        processor = Processor(self.store, "Asia/Shanghai", fail)
        processor.spacing_s = 0
        old_attempts = processor_module.AUDIO_GIVE_UP_ATTEMPTS
        processor_module.AUDIO_GIVE_UP_ATTEMPTS = 2
        try:
            processor.run_once()
            self.assertFalse(self._speech_for(audio).exists())
            processor.run_once()
            speech = self._speech_for(audio)
            self.assertEqual("failed", json.loads(speech.read_text(encoding="utf-8"))["skipped"])
            self.assertTrue(audio.exists())
            aged = time.time() - 25 * 3600
            os.utime(speech, (aged, aged))
            processor.run_once()
            self.assertFalse(audio.exists())
        finally:
            processor_module.AUDIO_GIVE_UP_ATTEMPTS = old_attempts

    def test_old_incoming_marks_and_kept_audio_are_bounded(self):
        import liferecord.processor as processor_module
        now = time.time()
        now_ms = int(now * 1000)
        old_ms = now_ms - 200 * 24 * 3600 * 1000
        recent_ms = now_ms - 3_600_000
        stale = self.store.incoming / "20200101T000000Z-aaaaaa"
        stale.mkdir()
        (stale / "a-1.aac").write_bytes(b"x")
        os.utime(stale, (now - 4 * 24 * 3600,) * 2)
        fresh = self.store.incoming / "20261102T080100Z-abc123"
        fresh.mkdir()
        part = fresh / ".a-1.aac.1.part"
        part.write_bytes(b"part")
        os.utime(part, (now - 2 * 24 * 3600,) * 2)
        write_json_atomic(self.store.state / "marks.json", [old_ms, recent_ms, recent_ms - 1000])
        aged = self.store.kept_audio / f"a-{old_ms}.aac"
        aged.write_bytes(b"old")
        os.utime(aged, (now - 200 * 24 * 3600,) * 2)
        (self.store.kept_audio / f"a-{recent_ms}.aac").write_bytes(b"new")
        cap = processor_module.MARK_KEEP_MAX
        processor_module.MARK_KEEP_MAX = 1
        try:
            self.processor.run_once()
        finally:
            processor_module.MARK_KEEP_MAX = cap
        self.assertFalse(stale.exists())
        self.assertTrue(fresh.exists())
        self.assertFalse(part.exists())
        marks = json.loads((self.store.state / "marks.json").read_text(encoding="utf-8"))
        self.assertEqual([recent_ms], marks)
        self.assertEqual([f"a-{recent_ms}.aac"], [p.name for p in self.store.kept_audio.glob("a-*.aac")])

    def test_kept_audio_count_cap(self):
        import liferecord.processor as processor_module
        now_ms = int(time.time() * 1000)
        for offset in (3000, 2000, 1000):
            (self.store.kept_audio / f"a-{now_ms - offset}.aac").write_bytes(b"x")
        cap = processor_module.KEPT_AUDIO_MAX
        processor_module.KEPT_AUDIO_MAX = 2
        try:
            self.processor.run_once()
        finally:
            processor_module.KEPT_AUDIO_MAX = cap
        left = sorted(p.name for p in self.store.kept_audio.glob("a-*.aac"))
        self.assertEqual([f"a-{now_ms - 2000}.aac", f"a-{now_ms - 1000}.aac"], left)


if __name__ == "__main__":
    unittest.main()


class GroupedTranscriptionTest(unittest.TestCase):
    """Small files close together go out as one request; a 429 stops the round without losing anything."""

    def setUp(self):
        import numpy as np
        from liferecord import vad as vad_module

        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "data")
        self.store.ensure()
        self.batch = self.store.batches / "20261103T120100Z-abc123"
        self.batch.mkdir(parents=True)
        self.t0 = int(datetime(2026, 11, 3, 20, 0, tzinfo=TZ).timestamp() * 1000)
        # Three 3.2 s files: two 10 s apart, the third ten minutes later.
        self.starts = [self.t0, self.t0 + 13_200, self.t0 + 600_000]
        for start in self.starts:
            adts_file(self.batch / f"a-{start}.aac", frames=50)
        self.original_decode = vad_module.decode_pcm
        vad_module.decode_pcm = lambda path: np.zeros(int(3.2 * 16000), dtype=np.float32)
        self.vad_module = vad_module

        class FakeVad:
            def regions(self, pcm):
                return [(1.0, 2.0)]

        self.vad = FakeVad()

    def tearDown(self):
        self.vad_module.decode_pcm = self.original_decode
        self.temp.cleanup()

    def speech(self, start):
        date, hour = Processor(self.store).hour_key(start)
        path = self.store.derived / date / hour / f"speech-a-{start}.json"
        return json.loads(path.read_text()) if path.exists() else None

    def test_nearby_files_share_one_request(self):
        calls = []

        def transcribe(path):
            calls.append(path.name)
            # The joined clip is: 1 s of file 1, 0.5 s gap, 1 s of file 2, 0.5 s gap.
            return [{"start": 0.2, "text": "我们开会吧"}, {"start": 1.6, "text": "好的"}] if len(calls) == 1 \
                else [{"start": 0.1, "text": "晚上吃什么"}]

        processor = Processor(self.store, "Asia/Shanghai", transcribe, self.vad)
        processor.spacing_s = 0
        processor.run_once()
        self.assertEqual(2, len(calls))
        first, second, third = (self.speech(s) for s in self.starts)
        self.assertEqual("我们开会吧", first["text"])
        self.assertEqual(self.starts[0] + 1200, first["segments"][0]["t"])
        self.assertEqual("好的", second["text"])
        self.assertEqual(self.starts[1] + 1100, second["segments"][0]["t"])
        self.assertEqual(2, first["sent_with"])
        self.assertEqual("晚上吃什么", third["text"])
        self.assertNotIn("sent_with", third)

    def test_rate_limit_pauses_the_round(self):
        from liferecord.asr import RateLimited

        def limited(path):
            raise RateLimited(30)

        processor = Processor(self.store, "Asia/Shanghai", limited, self.vad)
        processor.spacing_s = 0
        processor.run_once()
        self.assertTrue(all(self.speech(s) is None for s in self.starts))
        processor.transcriber = lambda path: [{"start": 0.0, "text": "补上了"}]
        processor.run_once()
        self.assertTrue(all(self.speech(s) is not None for s in self.starts))
        self.assertEqual("补上了", self.speech(self.starts[0])["text"])
