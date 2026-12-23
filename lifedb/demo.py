"""A small fictional day. No network, accounts, device scans or example databases."""

import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime

from .catalog import SOURCES
from .sources import browsing, commits, messages, music, phone
from .sources.storage import instant

DAY = "2026-04-08"
QUERY = """hits = messages(keyword="看鸟", part="sender_text")
out = []
for m in hits["items"]:
    nearby = browsing(**around(m["sent_at"], minutes=5))
    out.append([m["sender"], m["sender_text"], [p["title"] for p in nearby["items"]]])
out"""


def at(clock):
    return instant(f"{DAY}T{clock}:00+08:00")


def ms(clock):
    return int(datetime.fromisoformat(at(clock)).timestamp() * 1000)


def create(root):
    root.mkdir(parents=True, exist_ok=True)
    if any(root.iterdir()):
        raise ValueError("Demo needs a new or empty directory")

    @contextmanager
    def database(name):
        with closing(sqlite3.connect(root / SOURCES[name].filename)) as db, db:
            yield db

    invite = "下次想看鸟叫我，家里还有个闲着的望远镜。"
    rows = [
        ("m1", "08:10", "阿禾", dict(sender_text=invite)),
        ("m2", "08:11", "小许", dict(sender_text="我也去！", quoted=invite, quoted_sender="阿禾")),
        ("m3", "08:12", "阿禾", dict(sender_text="周六六点半，老桥北边集合？")),
        ("m4", "18:15", "南星", dict(forwarded=invite)),
    ]
    messages.load(
        root / "messages.sqlite",
        (
            json.dumps(
                dict(
                    id=mid,
                    sent_at=at(clock),
                    platform="demo",
                    chat_id="walk" if mid != "m4" else "other",
                    sender=name,
                    sender_id=name,
                    **fields,
                )
            )
            for mid, clock, name, fields in rows
        ),
    )

    with database("browsing") as db:
        browsing.ensure_schema(db)
        db.executemany(
            "INSERT INTO visits(profile,visit_id,visited_at,url,title,device) VALUES('demo',?,?,?,?,'local')",
            [
                (1, at("08:13"), "https://example.org/birds", "白鹭和苍鹭怎么分"),
                (2, at("19:30"), "https://example.org/books", "新书目录"),
            ],
        )
    with database("music") as db:
        music.ensure_schema(db)
        db.execute("INSERT INTO songs VALUES('a','清晨','虚构乐队','桥下',180)")
        db.execute("INSERT INTO plays VALUES('a',?,'pc','demo',166)", (at("08:07"),))
    with database("phone") as db:
        phone.ensure_schema(db)
        db.execute("INSERT INTO minutes VALUES('2026-04-08 08',?,0.2)", (ms("08:10"),))
        db.execute("INSERT INTO speech VALUES('2026-04-08 08',?,'这周六好像会下雨。')", (ms("08:12"),))
    with database("agents") as db:
        db.execute("""CREATE TABLE dialogs(id TEXT,device TEXT,source TEXT,thread_id TEXT,at TEXT,role TEXT,
            body TEXT,kind TEXT,model TEXT,parent TEXT,linked TEXT,project TEXT,masked INTEGER,
            signature TEXT, mirror INTEGER,PRIMARY KEY(id,device))""")
        db.execute(
            "INSERT INTO dialogs VALUES('a1','laptop','codex','t1',?,'user','下雨天怎么保养望远镜？','dialog',NULL,NULL,NULL,NULL,0,NULL,0)",
            (at("08:16"),),
        )
    with database("transactions") as db:
        db.execute("CREATE TABLE imports(metadata_json TEXT)")
        db.execute(
            "CREATE TABLE transactions(transaction_id TEXT PRIMARY KEY,occurred_at TEXT,direction TEXT,amount_fen INTEGER,record_json TEXT)"
        )
        db.execute(
            "INSERT INTO imports VALUES(?)",
            (json.dumps(dict(period_start=DAY, period_end=DAY, exported_at=at("22:00"))),),
        )
        db.execute(
            "INSERT INTO transactions VALUES('t1',?,'支出',1250,?)",
            (at("08:05"), json.dumps(dict(product="早餐"))),
        )
    with database("photos") as db:
        db.execute("CREATE TABLE photos(version TEXT PRIMARY KEY,kind TEXT,size INTEGER)")
        db.execute(
            "CREATE TABLE media_metadata(version TEXT PRIMARY KEY,taken_ms INTEGER,width INTEGER,height INTEGER,duration_ms INTEGER,favorite INTEGER)"
        )
        db.execute("INSERT INTO photos VALUES('v1','images',24000)")
        db.execute("INSERT INTO media_metadata VALUES('v1',?,800,600,NULL,1)", (ms("07:46"),))
    with database("highlights") as db:
        db.execute(
            "CREATE TABLE highlights(id TEXT PRIMARY KEY,marked_ms INTEGER NOT NULL,book TEXT,quote TEXT,note TEXT)"
        )
        db.execute(
            "INSERT INTO highlights VALUES('h1',?,'虚构读本','给猜想找一个反例。','试试空输入。')",
            (ms("09:00"),),
        )
    commits.install(
        root / "commits.sqlite",
        [
            dict(
                repo="demo",
                sha="a" * 40,
                subject="补上空输入测试",
                origin="local",
                mine=True,
                authored_at=at("09:06"),
                committed_at=at("09:08"),
            )
        ],
        at("09:30"),
    )
