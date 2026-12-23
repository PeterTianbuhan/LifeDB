"""Import user-exported WeChat XLSX bills, retaining immutable evidence and revisions."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

TZ = timezone(timedelta(hours=8))
HEADERS = (
    "交易时间",
    "交易类型",
    "交易对方",
    "商品",
    "收/支",
    "金额(元)",
    "支付方式",
    "当前状态",
    "交易单号",
    "商户单号",
    "备注",
)
FIELDS = (
    "occurred_at",
    "transaction_type",
    "counterparty",
    "product",
    "direction",
    "amount_fen",
    "payment_method",
    "status",
    "transaction_id",
    "merchant_id",
    "note",
)


def dumps(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def money(value):
    try:
        amount = Decimal(str(value).strip().replace("¥", "").replace("￥", "").replace(",", ""))
        fen = amount * 100
        if not amount.is_finite() or amount < 0 or fen != fen.to_integral_value():
            raise ValueError("Amount must be nonnegative, finite and exact to cents")
        return int(fen)
    except InvalidOperation:
        raise ValueError("Invalid amount") from None


def parse_rows(rows, sheet="Sheet1"):
    header = next((i for i, row in enumerate(rows[:100]) if tuple(row[:11]) == HEADERS), None)
    if header is None:
        raise ValueError("Unsupported bill columns; expected the official 11-column export")
    preamble = "\n".join(str(v) for row in rows[:header] for v in row if v is not None)
    period = re.search(r"起始时间：\[(.*?)\]\s*终止时间：\[(.*?)\]", preamble)
    generated = re.search(r"导出时间：\[(.*?)\]", preamble)
    total = re.search(r"共(\d+)笔记录", preamble)
    if not period or not generated or not total:
        raise ValueError("Missing export period, generation time or count")
    date = lambda value: datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
    start, end = map(date, period.groups())
    exported_at = date(generated[1])
    if start > end or end > exported_at:
        raise ValueError("Invalid export period")
    controls = {}
    for label, direction in [("收入", "收入"), ("支出", "支出"), ("中性交易", "/")]:
        match = re.search(re.escape(label) + r"：(\d+)笔\s+([\d,.]+)元", preamble)
        if not match:
            raise ValueError("Missing source control totals")
        controls[direction] = {"count": int(match[1]), "amount_fen": money(match[2])}
    records = []
    seen = set()
    for index, row in enumerate(rows[header + 1 :], header + 2):
        if all(v is None or v == "" for v in row):
            continue
        if len(row) < 11 or any(v not in (None, "") for v in row[11:]):
            raise ValueError(f"Unexpected column count at row {index}")
        values = list(row[:11])
        occurred = values[0] if isinstance(values[0], datetime) else date(str(values[0]).strip())
        if occurred.tzinfo is not None or not start <= occurred <= end:
            raise ValueError(f"Transaction outside export period at row {index}")
        # Excel numeric IDs may already have lost precision; never silently coerce them.
        if not isinstance(values[8], str) or not values[8].strip():
            raise ValueError(f"Missing or non-text transaction ID at row {index}")
        values = [str(v).strip() if v is not None else "" for v in values]
        values[0] = occurred.replace(tzinfo=TZ).isoformat()
        values[5] = money(row[5])
        record = dict(zip(FIELDS, values))
        if record["direction"] not in controls:
            raise ValueError(f"Unknown income/expense direction at row {index}")
        if record["transaction_id"] in seen:
            raise ValueError(f"Duplicate transaction ID within source at row {index}")
        seen.add(record["transaction_id"])
        record.update(source_sheet=sheet, source_row=index)
        records.append(record)
    actual = {
        d: {
            "count": sum(r["direction"] == d for r in records),
            "amount_fen": sum(r["amount_fen"] for r in records if r["direction"] == d),
        }
        for d in controls
    }
    if len(records) != int(total[1]) or actual != controls:
        raise ValueError("Detail does not reconcile to the official count/amount controls")
    return {
        "schema_version": 1,
        "timezone": "Asia/Shanghai",
        "sheet": sheet,
        "period_start": start.replace(tzinfo=TZ).isoformat(),
        "period_end": end.replace(tzinfo=TZ).isoformat(),
        "exported_at": exported_at.replace(tzinfo=TZ).isoformat(),
        "row_count": len(records),
        "controls": controls,
        "reconciled": True,
        "records": records,
    }


def parse_xlsx(data):
    import openpyxl

    book = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=False, keep_links=False)
    try:
        if len(book.worksheets) != 1:
            raise ValueError("Expected one official bill sheet")
        sheet = book.worksheets[0]
        if sheet.max_row > 200000 or sheet.max_column > 30:
            raise ValueError("Workbook exceeds supported bill dimensions")
        rows = []
        for cells in sheet.iter_rows():
            if any(c.data_type == "f" for c in cells):
                raise ValueError("Formulas are not accepted as original bill values")
            rows.append(tuple(c.value for c in cells))
        return parse_rows(rows, sheet.title)
    finally:
        book.close()


TRANSACTIONS_SELECT = """SELECT account,transaction_id,occurred_at,direction,amount_fen,transaction_type,
                 status,record_json,source_hash,exported_at FROM (
            SELECT o.*,i.exported_at, ROW_NUMBER() OVER (
              PARTITION BY o.account,o.transaction_id ORDER BY i.exported_at DESC,i.source_hash DESC
            ) AS revision_rank FROM observations o JOIN imports i
              ON o.account=i.account AND o.source_hash=i.source_hash
          ) WHERE revision_rank=1"""


def update_index(database, bill, source_hash, source_path, account):
    database.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(database)) as db, db:
        db.executescript(f"""
        CREATE TABLE IF NOT EXISTS imports(
          account TEXT, source_hash TEXT, exported_at TEXT, source_path TEXT,
          imported_at TEXT, metadata_json TEXT, PRIMARY KEY(account,source_hash));
        CREATE TABLE IF NOT EXISTS observations(
          account TEXT, source_hash TEXT, transaction_id TEXT, occurred_at TEXT,
          direction TEXT, amount_fen INTEGER, transaction_type TEXT, status TEXT,
          record_json TEXT, PRIMARY KEY(account,source_hash,transaction_id));
        CREATE VIEW IF NOT EXISTS transactions AS {TRANSACTIONS_SELECT};
        CREATE INDEX IF NOT EXISTS observations_time ON observations(occurred_at);
        """)
        db.execute("BEGIN IMMEDIATE")
        if db.execute(
            "SELECT 1 FROM imports WHERE account=? AND source_hash=?", (account, source_hash)
        ).fetchone():
            return {"status": "already_imported", "new_transactions": 0}
        known = {
            r[0] for r in db.execute("SELECT transaction_id FROM transactions WHERE account=?", (account,))
        }
        for r in bill["records"]:
            previous = db.execute(
                """SELECT o.record_json FROM observations o JOIN imports i
              ON o.account=i.account AND o.source_hash=i.source_hash
              WHERE o.account=? AND o.transaction_id=? AND i.exported_at=?""",
                (account, r["transaction_id"], bill["exported_at"]),
            ).fetchall()
            business = lambda obj: {key: obj[key] for key in FIELDS}
            if any(business(json.loads(old[0])) != business(r) for old in previous):
                raise ValueError("Conflicting transaction at the same export time; inspect sources")
        metadata = {k: v for k, v in bill.items() if k != "records"}
        db.execute(
            "INSERT INTO imports VALUES(?,?,?,?,?,?)",
            (
                account,
                source_hash,
                bill["exported_at"],
                source_path,
                datetime.now(TZ).isoformat(),
                dumps(metadata),
            ),
        )
        db.executemany(
            "INSERT INTO observations VALUES(?,?,?,?,?,?,?,?,?)",
            [
                (
                    account,
                    source_hash,
                    r["transaction_id"],
                    r["occurred_at"],
                    r["direction"],
                    r["amount_fen"],
                    r["transaction_type"],
                    r["status"],
                    dumps(r),
                )
                for r in bill["records"]
            ],
        )
        return {
            "status": "imported",
            "new_transactions": sum(r["transaction_id"] not in known for r in bill["records"]),
            "existing_transactions_observed": sum(r["transaction_id"] in known for r in bill["records"]),
        }


def save_evidence(path, data):
    if path.exists():
        if path.read_bytes() != data:
            raise ValueError("Existing evidence differs; refusing to overwrite")
    else:
        with path.open("xb") as output:
            output.write(data)


def import_file(path, root, account="self", *, index_dir=None):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", account):
        raise ValueError("Invalid account label")
    data = path.read_bytes()
    if len(data) > 32 * 1024 * 1024:
        raise ValueError("Bill exceeds 32 MiB")
    bill = parse_xlsx(data)
    digest = hashlib.sha256(data).hexdigest()
    folder = root / "evidence/finance/wechat" / account / digest
    folder.mkdir(parents=True, exist_ok=True)
    save_evidence(folder / "source.xlsx", data)
    save_evidence(folder / "records.jsonl", "".join(dumps(r) + "\n" for r in bill["records"]).encode("utf-8"))
    metadata = {k: v for k, v in bill.items() if k != "records"}
    metadata.update(source_sha256=digest, account=account)
    save_evidence(folder / "manifest.json", (dumps(metadata) + "\n").encode("utf-8"))
    result = update_index(
        (index_dir or root) / "finance.sqlite",
        bill,
        digest,
        str((folder / "source.xlsx").relative_to(root)),
        account,
    )
    return {
        **result,
        **metadata,
        "archive": str(folder),
        "note": "Official direction totals; refund/status details retained. Not net consumption.",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    parser.add_argument(
        "--account", default="self", help="Stable account label; do not change between monthly exports"
    )
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(import_file(args.file, args.root.resolve(), args.account), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
