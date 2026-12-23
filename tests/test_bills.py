import copy
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from components.desktop.wechat_bills import (
    HEADERS,
    import_file,
    money,
    parse_rows,
    update_index,
)


def rows():
    return [
        ("微信支付账单明细",),
        ("起始时间：[2026-09-01 00:00:00] 终止时间：[2026-09-30 23:59:59]",),
        ("导出时间：[2026-10-01 10:00:00]",),
        ("共3笔记录",),
        ("收入：1笔 2.00元",),
        ("支出：1笔 12.34元",),
        ("中性交易：1笔 50.00元",),
        HEADERS,
        (
            datetime(2026, 9, 2),
            "商户消费",
            "Shop",
            "Item",
            "支出",
            12.34,
            "零钱",
            "已退款¥2.00",
            "00012345678901234567890",
            "/",
            "/",
        ),
        (
            datetime(2026, 9, 3),
            "Shop-退款",
            "Shop",
            "Item",
            "收入",
            2,
            "零钱",
            "已退款(¥2.00)",
            "refund-1",
            "/",
            "/",
        ),
        (
            datetime(2026, 9, 4),
            "零钱提现",
            "Bank",
            "/",
            "/",
            50,
            "零钱",
            "提现已到账",
            "withdraw-1",
            "/",
            "/",
        ),
    ]


class WechatBillTests(unittest.TestCase):
    def test_evidence_and_index_can_have_separate_roots(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sample = root / "input.xlsx"
            sample.write_bytes(b"fixture")
            with patch("components.desktop.wechat_bills.parse_xlsx", return_value=parse_rows(rows())):
                receipt = import_file(sample, root, index_dir=root / "derived" / "indexes")
            self.assertEqual((Path(receipt["archive"]) / "source.xlsx").read_bytes(), b"fixture")
            self.assertTrue((root / "derived" / "indexes" / "finance.sqlite").is_file())
            self.assertFalse((root / "finance.sqlite").exists())

    def test_exact_money_and_identifier_and_refund_preservation(self):
        bill = parse_rows(rows())
        self.assertEqual(bill["records"][0]["transaction_id"], "00012345678901234567890")
        self.assertEqual(bill["records"][0]["amount_fen"], 1234)
        self.assertEqual(bill["records"][0]["status"], "已退款¥2.00")
        self.assertEqual(bill["controls"]["收入"], {"count": 1, "amount_fen": 200})
        self.assertEqual(money("￥1,234.56"), 123456)
        for bad in ("NaN", "Infinity", "-1", "0.001"):
            with self.assertRaises(ValueError):
                money(bad)

    def test_control_mismatch_rejected(self):
        source = rows()
        source[5] = ("支出：1笔 12.35元",)
        with self.assertRaises(ValueError):
            parse_rows(source)

    def test_duplicate_and_numeric_ids_rejected(self):
        for identity in ("00012345678901234567890", 12345678901234567890):
            source = rows()
            r = list(source[9])
            r[8] = identity
            source[9] = tuple(r)
            with self.assertRaises(ValueError):
                parse_rows(source)

    def test_period_bounds_rejected(self):
        source = rows()
        r = list(source[8])
        r[0] = datetime(2026, 10, 1)
        source[8] = tuple(r)
        with self.assertRaises(ValueError):
            parse_rows(source)

    def test_replay_overlap_and_account_separation(self):
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / "finance.sqlite"
            bill = parse_rows(rows())
            self.assertEqual(update_index(db, bill, "a", "a.xlsx", "self")["new_transactions"], 3)
            self.assertEqual(update_index(db, bill, "a", "a.xlsx", "self")["status"], "already_imported")
            self.assertEqual(update_index(db, bill, "b", "b.xlsx", "self")["new_transactions"], 0)
            self.assertEqual(update_index(db, bill, "a", "a.xlsx", "other")["new_transactions"], 3)
            with closing(sqlite3.connect(db)) as c:
                self.assertEqual(c.execute("SELECT COUNT(*) FROM transactions").fetchone()[0], 6)
                self.assertEqual(c.execute("SELECT COUNT(*) FROM observations").fetchone()[0], 9)

    def test_newer_status_wins_even_when_old_file_imported_later(self):
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / "finance.sqlite"
            old = parse_rows(rows())
            new = copy.deepcopy(old)
            new["exported_at"] = "2026-10-02T10:00:00+08:00"
            new["records"][0]["status"] = "已全额退款"
            update_index(db, new, "new", "new.xlsx", "self")
            update_index(db, old, "old", "old.xlsx", "self")
            with closing(sqlite3.connect(db)) as c:
                self.assertEqual(
                    c.execute(
                        "SELECT status FROM transactions WHERE transaction_id=?",
                        (new["records"][0]["transaction_id"],),
                    ).fetchone()[0],
                    "已全额退款",
                )
                self.assertEqual(c.execute("SELECT COUNT(*) FROM observations").fetchone()[0], 6)

    def test_same_timestamp_conflict_rolls_back_whole_import(self):
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / "finance.sqlite"
            bill = parse_rows(rows())
            update_index(db, bill, "a", "a.xlsx", "self")
            bill["records"][0]["status"] = "已全额退款"
            with self.assertRaises(ValueError):
                update_index(db, bill, "b", "b.xlsx", "self")
            with closing(sqlite3.connect(db)) as c:
                self.assertEqual(c.execute("SELECT COUNT(*) FROM imports").fetchone()[0], 1)
                self.assertEqual(c.execute("SELECT COUNT(*) FROM observations").fetchone()[0], 3)


if __name__ == "__main__":
    unittest.main()
