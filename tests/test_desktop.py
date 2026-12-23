import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from components.desktop import album_metadata, album_usb
from lifedb import CodeMode, demo
from lifedb.collectors import chrome
from lifedb.sources import messages


class DesktopTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_device_mismatch_does_not_initialize_or_read_the_album(self):
        args = ["album", "--root", str(self.root), "--serial", "selected", "--adb", "adb"]
        with (
            patch("sys.argv", args),
            patch.object(album_usb.subprocess, "check_output", return_value=b"other") as adb,
        ):
            with self.assertRaisesRegex(ValueError, "Unexpected Android device"):
                album_usb.main(expected_device=b"expected")
        self.assertEqual(adb.call_count, 1)
        self.assertFalse((self.root / "state").exists())

    def test_metadata_without_image_copy(self):
        path = self.root / "album.sqlite"
        fields = (1, 2048, 111, 0, 0, demo.ms("07:00"), 222, 100, 200, 0, "NULL", 1, "image/jpeg", 5, 1)
        output = "Row: 0 " + ", ".join(
            f"{key}={v}" for key, v in zip(album_metadata.COLUMNS.split(":"), fields, strict=True)
        )
        with patch("subprocess.check_output", side_effect=[output.encode(), b"No result found."]) as call:
            self.assertEqual(album_metadata.save(path, album_metadata.records(["adb"])), 1)
            self.assertTrue(all(c.args[0][-1].startswith("content query ") for c in call.call_args_list))
        with self.assertRaises(ValueError):
            album_metadata.save(path, [])
        hits = CodeMode(self.root).execute('sql("SELECT size AS bytes FROM photos WHERE favorite=1")')[
            "result"
        ]["items"]
        self.assertEqual([m["bytes"] for m in hits], [2048])
        self.assertEqual(list(self.root.iterdir()), [path])

    def test_never_replace_archive(self):
        folder = self.root / "state"
        folder.mkdir()
        album_usb.connect(self.root).close()
        with self.assertRaisesRegex(ValueError, "separate"):
            album_metadata.save(folder / "album.sqlite", [])

    def test_chrome(self):
        directory = self.root / "profiles" / "Default"
        directory.mkdir(parents=True)
        with closing(sqlite3.connect(directory / "History")) as db, db:
            db.executescript("""
                CREATE TABLE visits(id,visit_time,url,transition,visit_duration,originator_cache_guid);
                CREATE TABLE urls(id,url,title);
                CREATE TABLE keyword_search_terms(url_id,term);
                INSERT INTO urls VALUES(1,'https://example.org/path?token=sensitive','birds');
            """)
            db.execute(
                "INSERT INTO visits VALUES(1,?,1,1,0,NULL)",
                (demo.ms("08:10") * 1000 + chrome.WEBKIT_EPOCH_US,),
            )
        for count in (1, 0):
            result = chrome.collect(self.root / "browsing.sqlite", directory.parent)
            self.assertEqual(result["profiles"]["Default"]["new_visits"], count)
        hits = CodeMode(self.root).execute(
            'sql("SELECT title,url FROM browsing WHERE substr(visited_at,1,10)=?",["2026-04-08"])'
        )["result"]["items"]
        self.assertEqual([h["title"] for h in hits], ["birds"])
        self.assertNotIn("sensitive", str(hits))

    def test_streaming_replacement_rolls_back(self):
        path = self.root / "messages.sqlite"
        record = dict(
            id="m",
            platform="demo",
            sent_at=demo.at("09:00"),
            chat_id="c",
            sender_id="s",
            sender="S",
            sender_text="original",
        )
        self.assertEqual(messages.load(path, iter([record])), 1)
        with self.assertRaisesRegex(ValueError, "line 2"):
            messages.load(path, iter([dict(record, sender_text="new"), "broken"]))
        self.assertEqual(
            CodeMode(self.root).execute('sql("SELECT sender_text FROM messages")["items"][0]["sender_text"]')[
                "result"
            ],
            "original",
        )
