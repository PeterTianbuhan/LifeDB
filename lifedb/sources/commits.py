"""Commit observations. Local refs stay read-only. Import only an explicitly selected local repository."""

from __future__ import annotations

import re

from ..mcp_common import clip, like, string_arg
from . import reader
from .storage import instant, replace_snapshot, state

SCHEMA = """
CREATE TABLE IF NOT EXISTS commits (
    repo TEXT NOT NULL, sha TEXT NOT NULL, authored_at TEXT NOT NULL, committed_at TEXT NOT NULL,
    mine INTEGER, subject TEXT NOT NULL, origin TEXT NOT NULL, PRIMARY KEY(repo, sha));
CREATE INDEX IF NOT EXISTS commits_time ON commits(committed_at);
"""
NAME = re.compile(r"[\w.-]{1,80}")
HASH = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
ORIGINS = ("local", "public", "previous")
SENSITIVE = re.compile(
    r"(?i)\b(?:bearer\s+|(?:token|secret|password|api[ _-]?key|authorization)\s*[:=]\s*)\S+|"
    r"(?:https?|ssh)://\S+|[\w.+-]+@[\w.-]+|"
    r"\b(?:sk-|gh[pousr]_|github_pat_|AKIA|xox[baprs]-)[a-z0-9_./+=-]{12,}"
)


def subject(value):
    return clip(SENSITIVE.sub("[redacted]", value), 240)


def install(path, rows, checked_at):
    def validated(row):
        if not NAME.fullmatch(row["repo"]) or not HASH.fullmatch(row["sha"]):
            raise ValueError("Invalid repository or commit")
        if row["origin"] not in ORIGINS:
            raise ValueError("Unknown Git origin")
        mine = reader.flag(row, "mine")
        return (
            row["repo"],
            row["sha"],
            instant(row["authored_at"]),
            instant(row["committed_at"]),
            mine,
            subject(row["subject"]),
            row["origin"],
        )

    return replace_snapshot(path, SCHEMA, "commits", [validated(r) for r in rows], checked_at)


def definition(string, dates):
    return reader.definition(
        "commits",
        "查询 Git 提交",
        "Observed commits by committer time. origin: local branch, public branch, or previous observation "
        "outside the latest selected branch. repo is an alias. "
        "mine is an author email match with the local Git identity, not proof of authorship or deployment. "
        "keyword is literal text in the subject, sha is a hex prefix.",
        {
            **dates,
            "repo": string,
            "sha": string,
            "keyword": string,
            "mine": {"type": "boolean"},
            "origin": {"type": "string", "enum": list(ORIGINS)},
        },
    )


def search(db, args):
    keyword = string_arg(args, "keyword")
    sha = string_arg(args, "sha")
    if sha and not re.fullmatch("[a-fA-F0-9]{4,64}", sha):
        raise ValueError("sha must be a hex prefix of at least four digits")
    origin = string_arg(args, "origin")
    if origin is not None and origin not in ORIGINS:
        raise ValueError("Unknown Git origin")
    match = [
        ("repo=? COLLATE NOCASE", string_arg(args, "repo")),
        ("origin=?", origin),
        ("sha LIKE ?", sha.lower() + "%" if sha else None),
        ("subject LIKE ? ESCAPE '\\'", like(keyword) if keyword else None),
        ("mine=?", reader.flag(args, "mine")),
    ]
    count, first, last = db.execute(
        "SELECT COUNT(*), MIN(committed_at), MAX(committed_at) FROM commits"
    ).fetchone()

    def item(row):
        return {
            **{key: row[key] for key in ("repo", "sha", "authored_at", "committed_at", "subject", "origin")},
            "mine": None if row["mine"] is None else bool(row["mine"]),
        }

    return reader.page(
        db,
        args,
        name="commits",
        table="commits",
        columns="*",
        identity="repo||':'||sha",
        clock="committed_at",
        match=match,
        render=item,
        coverage={"commits": count, "from": first, "to": last, "checked_at": state(db)},
    )
