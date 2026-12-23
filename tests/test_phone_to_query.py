"""Offline, synthetic Android upload through the real server, indexer and Code Mode."""

import json
import sys
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / p) for p in ("components/server", "components/server/tests")]
import test_server as fixture

from lifedb import CodeMode
from lifedb.sources import phone as liferecord_index


class MobileToWorkTest(unittest.TestCase):
    def test_retry_search_and_daily_counts(self):
        fx = fixture.ServerTest()
        fx.setUp()
        self.addCleanup(fx.tearDown)
        batch = fx.make_batch(datetime(2026, 11, 2, 15, tzinfo=fixture.TZ))
        self.assertEqual(fx.upload(*batch)[0], 200)
        fx.processor.run_once()
        fx.processor.run_once()
        self.assertEqual(len(fx.heard), 1)
        status, body = fx.request("GET", "/v1/timeline/2026-11-02", token=fixture.READ)
        self.assertEqual(status, 200)
        hour = json.loads(body)["items"][0]
        folder = Path(fx.temp.name).resolve()
        target = folder / "liferecord.sqlite"
        source = folder / "data"
        self.assertGreater(liferecord_index.collect(target, source)["hours_read"], 0)
        self.assertEqual(liferecord_index.collect(target, source)["hours_read"], 0)
        api = CodeMode(folder)
        result = api.execute("""
day = timeline(date="2026-11-02", sources=["phone"])
slot = day["items"][0]
matches = phone(since=slot["since"], until=slot["until"], view="speech", keyword="组会")
[slot, len(matches["items"])]
""")["result"]
        slot, count = result
        self.assertEqual(slot["since"], hour["since"])
        for field in ("recorded_minutes", "speech_lines", "notice_count"):
            self.assertEqual(slot["phone"][field], hour[field])
        self.assertEqual(count, 1)
        self.assertNotIn("组会", json.dumps(slot, ensure_ascii=False))
