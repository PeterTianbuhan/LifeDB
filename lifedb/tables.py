"""SQL surfaces of the supplied collectors. Only listed fields reach a query."""

from .catalog import SOURCES
from .collectors.wechat_bills import TRANSACTIONS_SELECT
from .sources.photos import TAKEN_MS
from .sql import Table, inspect_table


def columns(text="", integer="", real=""):
    return {
        field: kind
        for fields, kind in ((text, "TEXT"), (integer, "INTEGER"), (real, "REAL"))
        for field in fields.split()
    }


# Logical name -> source, physical table, public columns, meaning of a row.
BILL_FIELDS = "counterparty product note payment_method".split()
TABLES = {
    "messages": (
        "messages",
        "messages",
        columns(
            "id platform conversation_id sender_id sender_name sent_at sender_text quoted quoted_sender forwarded unattributed"
        ),
        "以平台和会话区分对话。sender_text 是发言正文，引用、转发和归属不清的文字单独保存。",
    ),
    "highlights": (
        "highlights",
        "highlights",
        columns("id book quote note", "marked_ms"),
        "书摘。marked_ms 是标记时间，单位为毫秒。",
    ),
    "power": ("power", "power", columns("at event", "seq"), "Mac 睡眠和唤醒，at 为 UTC+8 时间。"),
    "transactions": (
        "transactions",
        "transactions",
        columns(
            "transaction_id occurred_at direction transaction_type status " + " ".join(BILL_FIELDS),
            "amount_fen",
        ),
        "微信账单，每个账户每笔交易的最新版本。金额为分，方向为支出、收入或 /。退款可能另记。",
    ),
    "browsing": (
        "browsing",
        "visits",
        columns(
            "profile visited_at url title host device transition search_term", "visit_id duration_seconds"
        ),
        "Chrome 访问时间，档案内 visit_id 唯一。",
    ),
    "music": (
        "music",
        "plays",
        columns("song_id played_at device source", "listened_seconds"),
        "每次播放，按 song_id 关联歌曲。",
    ),
    "songs": ("music", "songs", columns("song_id name artists album", "duration_seconds"), "歌曲元数据。"),
    "rankings": (
        "music",
        "rankings",
        columns("taken_on period song_id", "rank play_count"),
        "按天采集的榜单快照，不能累加为播放次数。",
    ),
    "replays": (
        "replays",
        "sessions",
        columns(
            "session_key attribution teaching_course_id recording_course_id course_name replay_id episode_id session_title "
            "session_time session_at coverage",
            "cue_count",
            "covered_seconds total_seconds",
        ),
        "课程回放。session_at 为授课时间，非观看时间。",
    ),
    "cues": (
        "replays",
        "cues",
        columns("session_key text", "idx", "start end"),
        "回放自动字幕，起止秒数，按 session_key 关联 replays。",
    ),
    "progress": (
        "progress",
        "progress",
        columns(
            "course_id episode_id course_name session_title session_time updated_at excerpt",
            "completed",
            "position_seconds",
        ),
        "每节课最新的续播位置，updated_at 为更新时间。excerpt 是附近字幕。",
    ),
    "commits": (
        "commits",
        "commits",
        columns("repo sha authored_at committed_at subject origin", "mine"),
        "Git 提交，提交时间与作者时间可能不同。",
    ),
    "photos": (
        "photos",
        "photos",
        columns("version kind", "size taken_ms width height duration_ms favorite"),
        "每个相册版本。taken_ms 为拍摄毫秒，未知为 NULL。",
    ),
    "agents": (
        "agents",
        "dialogs",
        columns("id device source thread_id at role body model parent linked project", "masked"),
        "Agent 对话，排除镜像和进度。user 角色不保证由本人撰写。",
    ),
}

PHONE = {
    "hours": (columns("hour"), "已有记录的小时，不保证完整。"),
    "minutes": (columns("hour", "t", "std"), "采样分钟。"),
    "speech": (columns("hour text", "t"), "环境录音转写，说话人未知。"),
    "steps": (columns("hour", "t total"), "设备累计步数，可能重置，不能直接求和。"),
    "screen": (columns("hour state", "t"), "屏幕状态。"),
    "display": (columns("hour state", "t"), "亮屏、熄屏和解锁事件。"),
    "apps": (columns("hour app state", "t"), "应用前后台事件。"),
    "battery": (columns("hour", "t percent charging plugged", "temp_c"), "电池采样。"),
    "network": (columns("hour transport", "t vpn metered validated"), "网络状态变化。"),
    "notices": (columns("hour app title text", "t"), "支付提示，不能用作交易凭证。"),
    "notes": (columns("hour kind detail", "t"), "记录器备注。"),
    "places": (columns("name", "place_id minutes named"), "识别出的停留地点及累计分钟。"),
}
TABLES.update(
    {
        "phone_" + table: ("phone", table, fields, desc + (" t 为 Unix 毫秒。" if "t" in fields else ""))
        for table, (fields, desc) in PHONE.items()
    }
)


def messages(db, alias, fields):
    # Use the same conversation and author names across normalized chat exports.
    physical = {"conversation_id": "chat_id", "sender_name": "sender"}
    required = {physical.get(k, k): v for k, v in fields.items()}
    if inspect_table(db, "messages", required, alias) != required:
        raise ValueError("Expected a normalized chat export")
    select = ",".join(f"{physical.get(key, key)} AS {key}" for key in fields)
    return f"SELECT {select} FROM {alias}.messages", {"messages": required}


def transactions(db, alias, fields):
    # The importer resolves overlapping exports. Its revision tables remain private.
    row = db.execute(
        f"SELECT sql FROM {alias}.sqlite_schema WHERE type='view' AND name='transactions'"
    ).fetchone()
    if not row or row[0].split() != ("CREATE VIEW transactions AS " + TRANSACTIONS_SELECT).split():
        raise ValueError("Review the bill view before querying it.")
    inputs = {
        "observations": "account source_hash transaction_id occurred_at direction amount_fen transaction_type status record_json".split(),
        "imports": ["account", "source_hash", "exported_at"],
    }
    for source, cols in inputs.items():
        inspect_table(db, source, cols, alias)
    inputs["transactions"] = (
        "transaction_id occurred_at direction amount_fen transaction_type status record_json".split()
    )
    parts = [f"json_extract(record_json,'$.{key}') AS {key}" if key in BILL_FIELDS else key for key in fields]
    return f"SELECT {','.join(parts)} FROM {alias}.transactions", inputs


def photos(db, alias, fields):
    item = db.execute(f"SELECT type,sql FROM {alias}.sqlite_schema WHERE name='photos'").fetchone()
    table = "photos"
    if item and item[0] == "view":
        if item[1].split() != "CREATE VIEW photos AS SELECT * FROM media_snapshot".split():
            raise ValueError("Expected the metadata collector's photos view")
        table = "media_snapshot"
    inputs = {
        table: ["version", "kind", "size"],
        "media_metadata": ["version", "taken_ms", "width", "height", "duration_ms", "favorite"],
    }
    for source, cols in inputs.items():
        inspect_table(db, source, cols, alias)
    return (
        f"""SELECT p.version,p.kind,p.size,
            {TAKEN_MS} AS taken_ms,width,height,duration_ms,favorite
            FROM {alias}.{table} p LEFT JOIN {alias}.media_metadata m ON p.version=m.version""",
        inputs,
    )


def agents(db, alias, fields):
    required = {**fields, "kind": "TEXT", "mirror": "INTEGER"}
    if inspect_table(db, "dialogs", required, alias) != required:
        raise ValueError("Unexpected dialogs schema")
    return f"SELECT {','.join(fields)} FROM {alias}.dialogs WHERE kind='dialog' AND mirror=0", {
        "dialogs": required
    }


def status(indexes, paths):
    def project(db, alias, fields):
        db.execute(
            "CREATE TABLE main.coverage(source TEXT,newest TEXT,checked_at TEXT,state TEXT,rows INTEGER)"
        )
        for name, index in indexes.items():
            item = index.inspect(paths.get(name))
            state = item.get("status", "ok" if item["present"] else "missing")
            db.execute(
                "INSERT INTO main.coverage VALUES(?,?,?,?,?)",
                (name, item.get("newest"), item.get("checked_at"), state, item.get("rows")),
            )
        return "SELECT * FROM main.coverage", {"coverage": fields}

    return Table(
        None,
        "status",
        columns("source newest checked_at state", "rows"),
        "索引覆盖。newest 是最新记录时间，checked_at 是来源报告的检查时间，缺库不代表零条。",
        project,
    )


def from_paths(paths):
    projections = {"messages": messages, "transactions": transactions, "photos": photos, "agents": agents}
    return {
        name: Table(paths[source], table, fields, description, projections.get(name))
        for name, (source, table, fields, description) in TABLES.items()
        if source in paths
    }


def indexes(root):
    if not root.is_dir():
        raise ValueError("Choose a directory of prepared indexes")
    paths = {name: root / spec.filename for name, spec in SOURCES.items()}
    return {**from_paths(paths), "status": status(SOURCES, paths)}
