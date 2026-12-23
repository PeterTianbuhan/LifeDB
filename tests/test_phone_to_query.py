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


class MobileToQueryTest(unittest.TestCase):
    program = """
slot=sql("SELECT hour, count(*) AS recorded_minutes FROM phone_minutes WHERE substr(hour,1,10)=? GROUP BY hour ORDER BY hour", ["2026-11-02"])["items"][0]
t=slot["hour"]
slot["speech_lines"]=sql("SELECT count(*) AS n FROM phone_speech WHERE hour=?", [t])["items"][0]["n"]
slot["notice_count"]=sql("SELECT count(*) AS n FROM phone_notices WHERE hour=?", [t])["items"][0]["n"]
matches=sql("SELECT t FROM phone_speech WHERE hour=? AND instr(text,?)",[t,"组会"])
[slot,len(matches["items"])]
"""

    def execute(self, folder, code):
        return CodeMode(folder).execute(code)["result"]

    def test_retry_search_and_daily_counts(self):
        fx = fixture.ServerTest()
        fx.setUp()
        self.addCleanup(fx.tearDown)
        batch = fx.make_batch(datetime(2026, 11, 2, 15, tzinfo=fixture.TZ))
        self.assertEqual(fx.upload(*batch)[0], 200)
        fx.processor.run_once()
        # A retry can confirm a lost commit response with the manifest alone.
        batch_id, folder = batch
        status, body = fx.request(
            "POST", f"/v1/batches/{batch_id}/commit", (folder / "manifest.json").read_bytes()
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["already"], "committed")
        fx.processor.run_once()
        self.assertEqual(len(fx.heard), 1)
        status, body = fx.request("GET", "/v1/timeline/2026-11-02", token=fixture.READ)
        self.assertEqual(status, 200)
        hours = json.loads(body)["items"]
        self.assertEqual(len(hours), 1)
        hour = hours[0]
        self.assertEqual(hour["notice_count"], 2)
        self.assertEqual(hour["speech_lines"], 1)
        folder = Path(fx.temp.name).resolve()
        target = folder / "liferecord.sqlite"
        source = folder / "data"
        self.assertGreater(liferecord_index.collect(target, source)["hours_read"], 0)
        self.assertEqual(liferecord_index.collect(target, source)["hours_read"], 0)
        result = self.execute(folder, self.program)
        slot, count = result
        self.assertEqual(slot["hour"], datetime.fromisoformat(hour["since"]).strftime("%Y-%m-%d %H"))
        for field in ("recorded_minutes", "speech_lines", "notice_count"):
            self.assertEqual(slot[field], hour[field])
        self.assertEqual(count, 1)
        self.assertNotIn("组会", json.dumps(slot, ensure_ascii=False))
