"""Read-only CLI against the in-process server used by the other tests."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_server  # noqa: E402
from liferecord import cli  # noqa: E402

READ = test_server.READ
TZ = test_server.TZ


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


class CliTest(unittest.TestCase):
    def setUp(self):
        self.fx = test_server.ServerTest("test_watchdog")
        self.fx.setUp()

    def tearDown(self):
        self.fx.tearDown()

    def invoke(self, argv, token=READ, url=None, unset_token=False):
        token_value = None if unset_token else token
        stdout, stderr = io.StringIO(), io.StringIO()
        with environ(LIFERECORD_URL=self.fx.base if url is None else url, LIFERECORD_READ_TOKEN=token_value):
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = cli.main(argv)
        out, err = stdout.getvalue(), stderr.getvalue()
        if token_value:
            self.assertNotIn(token_value, out)
            self.assertNotIn(token_value, err)
        self.assertNotIn(READ, out)
        self.assertNotIn(READ, err)
        self.assertNotIn("Bearer", out)
        self.assertNotIn("Bearer", err)
        return code, out, err

    def test_status_json_uses_bearer_header(self):
        seen = []
        real = cli.open_request

        def spy(request, timeout):
            seen.append(request)
            return real(request, timeout)

        with patch("liferecord.cli.open_request", spy):
            code, out, err = self.invoke(["--json", "status"])
        self.assertEqual(0, code, err)
        self.assertEqual("", err)
        payload = json.loads(out)
        self.assertIs(False, payload["ok"])
        self.assertEqual("never_seen", payload["problem"])
        self.assertIn("心跳", payload["message"])
        self.assertEqual(1, len(seen))
        request = seen[0]
        self.assertNotIn("token=", request.full_url.lower())
        self.assertNotIn(READ, request.full_url)
        self.assertEqual("Bearer " + READ, request.get_header("Authorization"))
        self.assertNotIn("Authorization", request.headers)
        self.assertEqual("Bearer " + READ, request.unredirected_hdrs.get("Authorization"))

    def test_status_human_and_auth_error(self):
        code, out, err = self.invoke(["status"])
        self.assertEqual(0, code, err)
        self.assertIn("还没有收到过手机的心跳。", out)
        self.assertIn("ok: no", out)
        self.assertIn("problem: never_seen", out)
        self.assertFalse(out.startswith("{"))

        code, out, err = self.invoke(["status"], token="wrong-read-token")
        self.assertEqual(cli.EXIT_UNAUTHORIZED, code)
        self.assertEqual("", out)
        self.assertEqual("unauthorized (401) for /v1/status\n", err)

        code, out, err = self.invoke(["status"], unset_token=True)
        self.assertEqual(cli.EXIT_USAGE, code)
        self.assertEqual("", out)
        self.assertEqual("set LIFERECORD_READ_TOKEN\n", err)

    def test_hours_json_includes_speech_from_the_fixture(self):
        hour = datetime(2026, 11, 2, 15, 0, tzinfo=TZ)
        batch_id, directory = self.fx.make_batch(hour)
        status, body = self.fx.upload(batch_id, directory)
        self.assertEqual(200, status, body)
        self.fx.processor.run_once()

        code, out, err = self.invoke(["--json", "hours", "2026-11-02", "15"])
        self.assertEqual(0, code, err)
        self.assertIn("下午三点在会议室开组会", json.loads(out)["text"])

        code, out, err = self.invoke(["hours", "2026-11-02", "15"])
        self.assertEqual(0, code, err)
        self.assertIn("下午三点在会议室开组会", out)
        self.assertTrue(out.startswith("# 2026-11-02 15:00"))

        code, out, err = self.invoke(["hours", "latest"])
        self.assertEqual(0, code, err)
        self.assertIn("没有数据", out)

    def test_timeline_is_small_authenticated_and_links_to_hour(self):
        hour = datetime(2026, 11, 2, 15, tzinfo=TZ)
        batch, directory = self.fx.make_batch(hour)
        self.assertEqual(self.fx.upload(batch, directory)[0], 200)
        self.fx.processor.run_once()
        code, out, err = self.invoke(["timeline", "2026-11-02", "--json"])
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(data["timezone"], "Asia/Shanghai")
        self.assertEqual(data["items"], [{
            "since": "2026-11-02T15:00:00+08:00", "until": "2026-11-02T16:00:00+08:00",
            "recorded_minutes": 60, "speech_lines": 1, "notice_count": 2, "marks": 1,
            "detail_path": "/v1/hours/2026-11-02/15",
        }])
        for value in ("开组会", "美团", "35.99", "1234"):
            self.assertNotIn(value, out)
        self.assertIn("开组会", self.invoke(["get", data["items"][0]["detail_path"]])[1])
        self.assertEqual(self.invoke(["timeline", "2026-11-02"], token=test_server.UPLOAD)[0], cli.EXIT_UNAUTHORIZED)
        self.assertEqual(self.fx.request("GET", "/v1/timeline/2026-02-30", token=READ)[0], 400)
        self.assertEqual(json.loads(self.invoke(["timeline", "2026-11-03", "--json"])[1])["items"], [])

    def test_summaries_read(self):
        status, _ = self.fx.request(
            "PUT", "/v1/summaries/2026-11-02/15", "15 点在会议室开组会。".encode(), token=READ)
        self.assertEqual(200, status)
        code, out, err = self.invoke(["summaries", "2026-11-02"])
        self.assertEqual(0, code, err)
        self.assertIn("开组会", out)
        code, out, err = self.invoke(["summaries", "2026-11-02", "--json"])
        self.assertEqual(0, code, err)
        self.assertEqual("15 点在会议室开组会。", json.loads(out)["text"].strip())

    def test_battery_and_health(self):
        code, out, err = self.invoke(["battery", "--days", "7", "--json"])
        self.assertEqual(0, code, err)
        self.assertIn("息屏", json.loads(out)["text"])
        code, out, err = self.invoke(["health"], unset_token=True)
        self.assertEqual(0, code, err)
        self.assertEqual("ok\n", out)

    def test_not_found_unreachable_and_query_token_refused(self):
        code, out, err = self.invoke(["get", "/v1/no-such"])
        self.assertEqual(cli.EXIT_NOT_FOUND, code)
        self.assertEqual("", out)
        self.assertEqual("not found (404) for /v1/no-such\n", err)

        code, out, err = self.invoke(["status"], url="http://127.0.0.1:1")
        self.assertEqual(cli.EXIT_UNREACHABLE, code)
        self.assertEqual("", out)
        self.assertEqual("cannot reach http://127.0.0.1:1\n", err)

        secret = "query-token-should-not-appear"
        with patch("liferecord.cli.open_request", side_effect=AssertionError("request was sent")):
            code, out, err = self.invoke(["get", f"/v1/status?token={secret}"], token=secret)
        self.assertEqual(cli.EXIT_USAGE, code)
        self.assertNotIn(secret, out + err)
        self.assertIn("LIFERECORD_READ_TOKEN", err)

        code, out, err = self.invoke(["status"], url=f"http://127.0.0.1:9/?token={secret}", token=secret)
        self.assertEqual(cli.EXIT_USAGE, code)
        self.assertNotIn(secret, out + err)
        self.assertNotIn("127.0.0.1:9", err)

    def test_module_entry_point(self):
        env = os.environ.copy()
        env["LIFERECORD_URL"] = self.fx.base
        env["LIFERECORD_READ_TOKEN"] = READ
        result = subprocess.run(
            [sys.executable, "-m", "liferecord.cli", "--json", "status"],
            cwd=str(Path(__file__).resolve().parents[1]),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIs(False, json.loads(result.stdout)["ok"])
        self.assertNotIn(READ, result.stdout)
        self.assertNotIn(READ, result.stderr)


if __name__ == "__main__":
    unittest.main()
