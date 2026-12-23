"""Synthetic offline exports through the same registered SQL interface as any table."""

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from lifedb import CodeMode
from lifedb.collectors import netease, playback, subtitles
from lifedb.registry import Registry


class PlaybackTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.output = self.root / "indexes"
        self.export = self.root / "account"
        self.key = subtitles.session_key("a", "b")
        self.folder = self.export / self.key
        self.folder.mkdir(parents=True)
        self.position = dict(
            course_id="a",
            episode_id="b",
            updated_at="2026-04-17T01:00:00Z",
            completed=False,
            position_seconds=6,
            device="omit-device",
        )
        self.snapshot = self.root / "positions.json"
        self.snapshot.write_text(json.dumps({"records": [self.position]}))
        self.file = self.folder / "subtitles.partial.json"
        self.track = dict(
            version=1,
            signature="omit-secret",
            cues=[dict(start=2, end=8, text="by the lake"), dict(start=800, end=810, text="much later")],
        )
        self.file.write_text(json.dumps(self.track))

    def collect(self):
        return json.loads(
            subprocess.check_output(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "lifedb.collectors.playback",
                    str(self.output),
                    "--subtitles",
                    str(self.export),
                    "--progress",
                    str(self.snapshot),
                ]
            )
        )

    def test_offline_progress_and_partial_subtitles_through_sql(self):
        for _ in range(2):
            self.assertEqual(self.collect(), dict(sessions=1, cues=2, unknown=1, partial=1, positions=1))
        reg = Registry(self.root / "catalog.sqlite", self.output)
        reg.register(
            "watch",
            "progress.sqlite",
            "progress",
            ["position_seconds", "updated_at", "excerpt"],
            "Latest state",
        )
        reg.register(
            "video",
            "replay-transcripts.sqlite",
            "sessions",
            ["session_key", "coverage", "attribution"],
            "Tracks",
        )
        reg.register("lines", "replay-transcripts.sqlite", "cues", ["session_key", "start", "text"], "Cues")
        client = CodeMode(self.output, registry=reg)
        row = client.execute('sql("SELECT * FROM watch")')["result"]["items"][0]
        self.assertEqual(row["updated_at"], "2026-04-17T09:00:00.000000+08:00")
        self.assertEqual(json.loads(row["excerpt"])["text"], "by the lake")
        query = 'sql("SELECT text,coverage,attribution FROM video JOIN lines USING(session_key) WHERE instr(text,?)", ["lake"])'
        self.assertEqual(
            client.execute(query)["result"]["items"],
            [{"text": "by the lake", "coverage": "partial", "attribution": "unknown"}],
        )
        for index in self.output.glob("*.sqlite"):
            self.assertNotIn(b"omit-", index.read_bytes())
        self.snapshot.write_text(json.dumps({"records": [dict(self.position, position_seconds=400)]}))
        (self.folder / "subtitles.json").write_text(
            json.dumps(dict(self.track, cues=[dict(start=3, end=6, text="lake")]))
        )
        self.assertEqual(self.collect()["partial"], 0)
        self.assertIsNone(client.execute('sql("SELECT excerpt FROM watch")')["result"]["items"][0]["excerpt"])
        self.assertEqual(client.execute(query)["result"]["items"][0]["text"], "lake")

    def test_invalid_snapshot_preserves_previous_cues(self):
        groups = subtitles.folders([self.export])
        path = self.output / "index.sqlite"
        subtitles.index(path, groups, {self.key: {"course_name": "Test course"}})
        before = path.read_bytes()
        self.file.write_text("{")
        with self.assertRaises(ValueError):
            subtitles.index(path, groups, {})
        self.assertEqual(path.read_bytes(), before)
        for bad in ([self.position] * 2, [dict(self.position, position_seconds=-1)], [{}]):
            with self.assertRaises(ValueError):
                playback.records(bad)

    def test_music_from_explicit_offline_copy(self):
        source = self.root / "input.sqlite"
        with closing(sqlite3.connect(source)) as db, db:
            db.executescript("""
                CREATE TABLE playingCount(resourceId,updateTime,playDuration,resourceType);
                INSERT INTO playingCount VALUES ('8',1000,12,'track'),('9',2000,16,'video');
                CREATE TABLE dbTrack(jsonStr);
                CREATE TABLE historyTracks(jsonStr);
            """)
            track = dict(id=8, name="Green", artists=[{"name": "Demo"}], duration=62000, unused="omit-this")
            db.execute("INSERT INTO dbTrack VALUES (?)", (json.dumps(track),))
        before = source.read_bytes()
        self.assertEqual(netease.index(source, self.output), 1)
        self.assertEqual(netease.index(source, self.output), 0)
        self.assertEqual(before, source.read_bytes())
        self.assertNotIn(b"omit-this", (self.output / "music.sqlite").read_bytes())
        items = CodeMode(self.output).execute("music()")["result"]["items"]
        self.assertEqual([row["song"] for row in items], ["Green"])
        self.assertEqual(items[0]["played_at"], "1970-01-01T08:00:01+08:00")
        with self.assertRaises(ValueError):
            netease.index(self.output / "music.sqlite", self.output)
