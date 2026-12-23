"""Ranking snapshots and the all-time play_count difference, on synthetic rows only."""

import sqlite3
import unittest

from lifedb.sources import music as nm


def seen(day, sid, name, artist, count):
    return {"taken_on": day, "song_id": sid, "song": name, "artists": artist, "play_count": count}


def by_attr(rows, attribution):
    return [row for row in rows if row["attribution"] == attribution]


class EstimateTests(unittest.TestCase):
    def test_first_snapshot_is_a_baseline_not_that_days_plays(self):
        rows = nm.estimate_daily_plays([seen("2026-11-01", "2", "海の形", "昙轩", 519)], ["2026-11-01"])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "baseline")
        self.assertIsNone(rows[0]["estimated_plays"])
        self.assertEqual(rows[0]["all_time_after"], 519)
        self.assertIn("not plays on 2026-11-01", rows[0]["note"])

    def test_consecutive_days_and_a_real_zero(self):
        rows = nm.estimate_daily_plays(
            [
                seen("2026-11-01", "2", "海の形", "昙轩", 519),
                seen("2026-11-02", "2", "海の形", "昙轩", 523),
                seen("2026-11-03", "2", "海の形", "昙轩", 523),
            ],
            ["2026-11-01", "2026-11-02", "2026-11-03"],
        )
        day = by_attr(rows, "snapshot_day")
        self.assertEqual(
            [(row["to_date"], row["estimated_plays"], row["raw_delta"]) for row in day],
            [("2026-11-02", 4, 4), ("2026-11-03", 0, 0)],
        )
        self.assertEqual(day[0]["estimated_per_day"], 4)
        self.assertIn("previous day's snapshot", day[0]["note"])

    def test_missing_snapshot_days_are_spread_across_the_gap(self):
        rows = nm.estimate_daily_plays(
            [
                seen("2026-11-01", "2", "海の形", "昙轩", 500),
                seen("2026-11-04", "2", "海の形", "昙轩", 530),
            ],
            ["2026-11-01", "2026-11-04"],
        )
        gap = by_attr(rows, "spread_across_gap")
        self.assertEqual(len(gap), 1)
        self.assertEqual(gap[0]["from_date"], "2026-11-02")
        self.assertEqual(gap[0]["to_date"], "2026-11-04")
        self.assertEqual(
            (gap[0]["span_days"], gap[0]["estimated_plays"], gap[0]["estimated_per_day"]), (3, 30, 10)
        )
        self.assertIn("spread evenly", gap[0]["note"])
        self.assertEqual(by_attr(rows, "left_top_list"), [])

        uneven = nm.estimate_daily_plays(
            [
                seen("2026-11-01", "2", "海の形", "昙轩", 0),
                seen("2026-11-04", "2", "海の形", "昙轩", 10),
            ],
            ["2026-11-01", "2026-11-04"],
        )
        self.assertEqual(by_attr(uneven, "spread_across_gap")[0]["estimated_per_day"], 3.33)

    def test_a_falling_count_is_clamped_to_zero(self):
        rows = nm.estimate_daily_plays(
            [
                seen("2026-11-01", "2", "海の形", "昙轩", 100),
                seen("2026-11-02", "2", "海の形", "昙轩", 88),
            ],
            ["2026-11-01", "2026-11-02"],
        )
        reset = by_attr(rows, "clamped_reset")[0]
        self.assertEqual(
            (reset["estimated_plays"], reset["raw_delta"], reset["estimated_per_day"]), (0, -12, 0)
        )
        self.assertIn("clamped to 0", reset["note"])

        gapped = nm.estimate_daily_plays(
            [
                seen("2026-11-01", "2", "海の形", "昙轩", 100),
                seen("2026-11-04", "2", "海の形", "昙轩", 95),
            ],
            ["2026-11-01", "2026-11-04"],
        )
        gap = by_attr(gapped, "clamped_reset")[0]
        self.assertEqual(gap["estimated_plays"], 0)
        self.assertIn("3 days", gap["note"])

    def test_leaving_the_chart_is_unknown_and_a_return_is_a_new_baseline(self):
        dates = ["2026-11-01", "2026-11-02", "2026-11-03", "2026-11-04"]
        rows = nm.estimate_daily_plays(
            [
                seen("2026-11-01", "a", "Alpha", "Ada", 10),
                seen("2026-11-01", "b", "Beta", "Bea", 40),
                seen("2026-11-02", "b", "Beta", "Bea", 45),
                seen("2026-11-03", "a", "Alpha", "Ada", 14),
                seen("2026-11-03", "b", "Beta", "Bea", 45),
                seen("2026-11-04", "b", "Beta", "Bea", 46),
            ],
            dates,
        )
        alpha = [row for row in rows if row["song_id"] == "a"]
        self.assertTrue(all(row["estimated_plays"] != 0 for row in alpha))
        self.assertTrue(all(row["estimated_plays"] != 4 for row in alpha))
        unknown = by_attr(alpha, "left_top_list")
        self.assertEqual(
            [(row["from_date"], row["to_date"], row["estimated_plays"]) for row in unknown],
            [("2026-11-02", "2026-11-02", None), ("2026-11-04", "2026-11-04", None)],
        )
        self.assertIn("not zero", unknown[0]["note"])
        back = by_attr(alpha, "reappeared")[0]
        self.assertIsNone(back["estimated_plays"])
        self.assertEqual(back["all_time_after"], 14)
        self.assertIn("not differenced", back["note"])
        beta = [row for row in rows if row["song_id"] == "b" and row["attribution"] == "snapshot_day"]
        self.assertEqual([row["estimated_plays"] for row in beta], [5, 0, 1])

    def test_a_missing_count_is_unknown_not_zero(self):
        rows = nm.estimate_daily_plays(
            [
                seen("2026-11-01", "2", "海の形", "昙轩", 10),
                seen("2026-11-02", "2", "海の形", "昙轩", None),
            ],
            ["2026-11-01", "2026-11-02"],
        )
        missing = by_attr(rows, "missing_play_count")[0]
        self.assertIsNone(missing["estimated_plays"])
        self.assertEqual(missing["status"], "unknown")
        self.assertIn("not zero", missing["note"])


class SnapshotQueryTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        nm.ensure_schema(self.db)
        self.add_song("1", "海の形", "昙轩", "海 album")
        self.add_song("2", "Weather", "Lany", "Weather album")
        self.add_song("3", "100% sure", "Percent", None)
        self.add_song("4", "Track", "Ada", "OnlyAlbum")
        # Song 1 stays on the all-time chart, then leaves it on Nov 5. Nov 3 was not collected.
        self.rank("2026-11-01", "all", 1, "1", 500)
        self.rank("2026-11-01", "week", 2, "1", 12)
        self.rank("2026-11-01", "week", 1, "2", 4)
        self.rank("2026-11-02", "all", 1, "1", 510)
        self.rank("2026-11-02", "week", 1, "1", 20)
        self.rank("2026-11-04", "all", 1, "1", 540)
        self.rank("2026-11-04", "all", 2, "4", 7)
        self.rank("2026-11-05", "all", 1, "4", 7)
        self.rank("2026-11-05", "week", 1, "3", 1)
        self.db.execute(
            "INSERT INTO plays VALUES('1', '2026-11-05T12:00:00+08:00', 'pc', 'api_recent', NULL)"
        )
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def add_song(self, sid, name, artist, album):
        self.db.execute("INSERT INTO songs VALUES(?,?,?,?,NULL)", (sid, name, artist, album))

    def rank(self, day, period, rank, sid, count):
        self.db.execute("INSERT INTO rankings VALUES(?,?,?,?,?)", (day, period, rank, sid, count))

    def test_rankings_by_date_and_by_song(self):
        nov1 = nm.search_music(self.db, {"view": "rankings", "since": "2026-11-01", "until": "2026-11-02"})
        self.assertEqual(
            [(row["song"], row["week_play_count"], row["all_time_play_count"]) for row in nov1["items"]],
            [("Weather", 4, None), ("海の形", 12, 500)],
        )
        self.assertEqual(nov1["items"][1]["taken_on"], "2026-11-01")
        self.assertEqual((nov1["items"][1]["week_rank"], nov1["items"][1]["all_time_rank"]), (2, 1))
        titled = nm.search_music(self.db, {"view": "rankings", "keyword": "海の"})["items"]
        self.assertTrue(titled)
        self.assertTrue(all(row["song"] == "海の形" for row in titled))
        self.assertEqual(
            nm.search_music(self.db, {"view": "rankings", "keyword": "Lany"})["items"][0]["song"], "Weather"
        )
        self.assertEqual(nm.search_music(self.db, {"view": "rankings", "keyword": "OnlyAlbum"})["items"], [])
        self.assertEqual(
            [
                row["song"]
                for row in nm.search_music(self.db, {"view": "rankings", "keyword": "100%"})["items"]
            ],
            ["100% sure"],
        )
        # A literal % must not match every title; it only matches the song that contains one.
        self.assertEqual(
            [row["song"] for row in nm.search_music(self.db, {"view": "rankings", "keyword": "%"})["items"]],
            ["100% sure"],
        )
        later = nm.search_music(
            self.db, {"view": "rankings", "since": "2026-11-04T15:00:00+08:00", "until": "2026-11-05"}
        )
        self.assertEqual({row["taken_on"] for row in later["items"]}, {"2026-11-04"})
        self.assertEqual(nov1["rankings"]["days"], 4)
        self.assertNotIn("estimated_plays", nov1)

    def test_rankings_pages_stay_in_one_filter(self):
        first = nm.search_music(self.db, {"view": "rankings", "keyword": "昙", "limit": 1})
        self.assertTrue(first["page"]["has_more"])
        rest = []
        cursor = first["page"]["next_cursor"]
        while cursor:
            page = nm.search_music(
                self.db, {"view": "rankings", "keyword": "昙", "limit": 1, "cursor": cursor}
            )
            rest.extend(page["items"])
            cursor = page["page"]["next_cursor"]
        days = [first["items"][0]["taken_on"]] + [row["taken_on"] for row in rest]
        self.assertEqual(days, ["2026-11-04", "2026-11-02", "2026-11-01"])
        with self.assertRaises(ValueError):
            nm.search_music(
                self.db, {"view": "rankings", "keyword": "Lany", "cursor": first["page"]["next_cursor"]}
            )

    def test_estimated_view_is_labelled_and_separate_from_plays(self):
        plays = nm.search_music(self.db, {})
        self.assertEqual(plays["view"], "plays")
        self.assertNotIn("estimated_plays", plays)
        self.assertEqual([row["song"] for row in plays["items"]], ["海の形"])
        top = nm.search_music(self.db, {"view": "top"})
        self.assertEqual((top["items"][0]["song"], top["items"][0]["plays"]), ("海の形", 1))
        self.assertEqual(top["netease_all_time_top"], [{"song": "Track", "artists": "Ada", "play_count": 7}])
        self.assertNotIn("estimated_plays", top)

        estimated = nm.search_music(self.db, {"view": "estimated", "keyword": "昙"})
        self.assertTrue(all(row["estimate"] is True for row in estimated["items"]))
        section = estimated["estimated_plays"]
        self.assertEqual(section["label"], "estimate")
        self.assertEqual(section["derived_from"], "official_all_time_play_count")
        self.assertEqual(section["separate_from"], "per_play_history")
        self.assertEqual(section["snapshot_days"], 4)
        kinds = [(row["to_date"], row["attribution"], row["estimated_plays"]) for row in estimated["items"]]
        self.assertEqual(
            kinds,
            [
                ("2026-11-05", "left_top_list", None),
                ("2026-11-04", "spread_across_gap", 30),
                ("2026-11-02", "snapshot_day", 10),
                ("2026-11-01", "baseline", None),
            ],
        )
        spread = estimated["items"][1]
        self.assertEqual(
            (
                spread["from_date"],
                spread["span_days"],
                spread["estimated_per_day"],
                spread["all_time_before"],
            ),
            ("2026-11-03", 2, 15, 510),
        )
        self.assertNotIn("note", spread)
        self.assertNotIn("rules", section)
        self.assertIsNone(estimated["items"][0]["estimated_plays"])
        closed = nm.search_music(
            self.db, {"view": "estimated", "keyword": "昙", "since": "2026-11-04", "until": "2026-11-05"}
        )
        self.assertEqual([row["attribution"] for row in closed["items"]], ["spread_across_gap"])
        absent = nm.search_music(
            self.db, {"view": "estimated", "keyword": "昙", "since": "2026-11-05", "until": "2026-11-06"}
        )
        self.assertEqual([row["attribution"] for row in absent["items"]], ["left_top_list"])

        stayed = nm.search_music(self.db, {"view": "estimated", "keyword": "Ada"})["items"]
        self.assertEqual(
            [(row["attribution"], row["estimated_plays"]) for row in stayed],
            [("snapshot_day", 0), ("baseline", None)],
        )
        empty = nm.search_music(self.db, {"view": "estimated", "keyword": "nope"})
        self.assertEqual(empty["items"], [])
        self.assertEqual(empty["estimated_plays"]["label"], "estimate")
