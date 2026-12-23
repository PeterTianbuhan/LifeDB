"""Append-only dialog collector. Reads only the supplied local files."""

import argparse
import contextlib
import datetime as dt
import hashlib
import json
import re
import sqlite3
from pathlib import Path

try:
    from compression import zstd
except ImportError:
    try:
        import zstandard as zstd
    except ImportError:
        zstd = None

TZ = dt.timezone(dt.timedelta(hours=8))


def stamp(s):
    t = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    if not t.tzinfo:
        t = t.replace(tzinfo=dt.timezone.utc)
    return t.astimezone(TZ).isoformat(timespec="microseconds")


def digest(x):
    return hashlib.sha256(x.encode("utf8")).hexdigest()


def js(x):
    return json.dumps(x, ensure_ascii=False, separators=(",", ":"))


SECRET = re.compile(
    r'(?i)(?:-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----|\b(?:sk-(?:proj-|ant-)?|gh[pousr]_|github_pat_|xox[baprs]-|AIza|AKIA|ASIA|eyJ)[A-Za-z0-9_./+=-]{16,}|(?:bearer\s+|(?:password|passwd|api[_-]?key|access[_-]?key|secret|(?:refresh_|access_)?token|cookie|authorization|密码|密钥)\b["\x27 ]*[:=：]\s*["\x27 ]*)[^\s,;"\x27]{6,}|https?://[^/\s]+:[^/\s]+@|data:[^,\s]{1,90};base64,[a-z0-9+/=]{40,}|[a-z0-9+/]{300,}={0,2})'
)
SKIP = (
    "<wake",
    "<recommended_plugins",
    "<in-app-browser-context",
    "<heartbeat",
    "<external_codex_apps_",
    "<realtime_delegation",
    "<agent-message",
    "<codex_internal_context",
    "<relay",
    "<artifact-content-authored-by-",
    "<project_claude_message",
    "# AGENTS.md instructions",
    "<environment_context>",
    "<permissions instructions>",
    "<INSTRUCTIONS>",
    "<user_instructions>",
    "<turn_aborted>",
    "<subagent_notification>",
    "<collaboration_mode>",
    "<system-reminder>",
    "<local-command",
    "<command-name>",
    "<task-notification>",
    "<teammate-message",
    "<system_instructions>",
    "<command-message>",
    "<image name=",
    "<skill>",
    "<developer_instructions>",
)


def clean_text(c, role):
    if isinstance(c, str):
        c = [{"text": c, "type": "text"}]
    out = []
    for b in c or []:
        if not isinstance(b, dict) or b.get("type") not in ("text", "input_text", "output_text"):
            continue
        v = b.get("text") or ""
        if role == "user" and v.lstrip().startswith(SKIP):
            continue
        if role == "user" and v.startswith("<send_user_message_question_reply>"):
            try:
                ans = json.loads(v.split(">", 1)[1].split("</send_user_message_question_reply>")[0])
                v = "\n".join(str(x["answer"]) for x in ans)
            except (ValueError, KeyError, TypeError):
                pass
        out.append(v)
    return "\n".join(out)


def entry(
    src,
    sid,
    mid,
    tm,
    role,
    body,
    model="",
    kind="dialog",
    parent="",
    native="",
    project="",
    *,
    device="local",
):
    if not body.strip() or role not in ("user", "assistant") or not tm or not sid:
        return
    text, n = SECRET.subn("[REDACTED]", body)
    t = stamp(tm)
    key = digest(js([src, sid, mid, role, t, text]))
    return [
        key,
        device,
        src,
        sid,
        t,
        role,
        text,
        kind,
        str(model or "")[:150],
        parent or "",
        native or "",
        SECRET.sub("[REDACTED]", project or "")[:140],
        n,
    ]


def parse_file(f, source, links, *, device="local"):
    if f.suffix == ".zst" and zstd is None:
        raise ValueError("Install zstandard for .zst inputs")
    opener = zstd.open if f.suffix == ".zst" else open
    sid = f.name.split(".")[0]
    parent = model = project = ""
    kind = "dialog"
    if "subagents" in f.parts or sid.startswith("agent-"):
        return
    with opener(f, "rb") as r:
        for ix, line in enumerate(r):
            if not line.strip():
                continue
            if source == "codex" and not any(
                k in line[:320] for k in (b'"session_meta"', b'"response_item"', b'"turn_context"')
            ):
                continue

            if source == "claude" and b'"api-request-blob"' in line[:140]:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                if not line.endswith(b"\n"):
                    raise IOError("unfinished record")
                raise
            t = d.get("type")
            tm = d.get("timestamp")
            if source == "codex":
                a = d.get("payload") or {}
                if t == "session_meta":
                    src = a.get("source")
                    ts = str(a.get("thread_source", ""))
                    if (
                        "subagent" in str(src)
                        or ts.startswith(("guardian", "subagent"))
                        or a.get("agent_path") not in (None, "", "/root")
                    ):
                        return
                    sid = a.get("id") or a.get("session_id") or sid
                    parent = a.get("forked_from_id") or a.get("parent_thread_id") or ""
                    project = Path(a.get("cwd") or "").name
                    kind = (
                        "background"
                        if any(s in ts for s in ("automation", "heartbeat", "agent_created", "scheduled"))
                        or src == "exec"
                        else "dialog"
                    )
                    continue
                if t == "turn_context":
                    model = a.get("model") or model
                    continue
                if t != "response_item" or a.get("type") != "message":
                    continue
                mid = a.get("id") or str(ix)
            else:
                if t not in ("user", "assistant") or d.get("isSidechain") or d.get("isMeta"):
                    continue
                a = d.get("message") or {}
                mid = d.get("uuid") or str(ix)
                sid = d.get("sessionId") or sid
                model = a.get("model") or model
                project = Path(d.get("cwd") or "").name
            role = a.get("role")
            if role not in ("user", "assistant"):
                continue
            phase = "progress" if a.get("phase") == "commentary" and kind == "dialog" else kind
            if sid in links and links[sid][1]:
                phase = "background"
            body = clean_text(a.get("content"), role)
            if body.startswith(
                (
                    "This session is being continued from a previous conversation",
                    "Current date:",
                    "[Automated",
                    "<automation",
                    "<user_event>",
                )
            ):
                phase = "background"
            row = entry(
                source,
                sid,
                mid,
                tm,
                role,
                body,
                model,
                phase,
                parent,
                links.get(sid, ("", False))[0],
                project,
                device=device,
            )
            if row:
                yield row


def collect(directory, source, files):
    directory.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(directory / "agents.sqlite")) as db, db:
        return index(db, source, files)


def index(db, source, files):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS dialogs(id TEXT,device TEXT,source TEXT,thread_id TEXT,at TEXT,role TEXT,body TEXT,kind TEXT,model TEXT,parent TEXT,linked TEXT,project TEXT,masked INTEGER,signature TEXT,mirror INTEGER DEFAULT 0,PRIMARY KEY(id,device));
    CREATE INDEX IF NOT EXISTS by_time ON dialogs(at,id);
    CREATE INDEX IF NOT EXISTS by_session ON dialogs(thread_id,at);
    CREATE INDEX IF NOT EXISTS by_match ON dialogs(signature,at);
    """)
    count = 0
    for file in files:
        for row in parse_file(file, source, {}):
            k, dev, s, tid, t, role, body, kind, model, parent, link, project, n = row
            when = dt.datetime.fromisoformat(t)
            sig = digest(role + "\n" + body.strip())[:32]
            if db.execute("select 1 from dialogs where id=? and device=?", (k, dev)).fetchone():
                continue
            lo, hi = [
                (when + dt.timedelta(seconds=a)).isoformat(timespec="microseconds") for a in (-120, 120)
            ]
            rank = lambda source: {"t3": 0, "codex": 1, "claude": 2}[source]
            mirror = 0
            for rid, ds, rs, rt, at, lk in db.execute(
                "select id,device,source,thread_id,at,linked from dialogs where signature=? and at between ? and ?",
                (sig, lo, hi),
            ).fetchall():
                if not (
                    k == rid
                    or (rt == tid and at == t)
                    or (s != rs and (link == rt or lk == tid))
                    or (len(body.strip()) > 40 and at == t)
                ):
                    continue
                if rank(rs) <= rank(s):
                    mirror = 1
                else:
                    db.execute("update dialogs set mirror=1 where id=? and device=?", (rid, ds))
            db.execute("insert into dialogs values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", row + [sig, mirror])

            count += 1
    return count


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("source", choices=["codex", "claude"])
    parser.add_argument("directory", type=Path)
    parser.add_argument("files", type=Path, nargs="+")
    args = parser.parse_args()
    print(collect(args.directory, args.source, args.files))
