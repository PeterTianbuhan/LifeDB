"""Explicit local Git indexing. No fetch or access to uncommitted files."""

import os
import subprocess
from contextlib import closing
from pathlib import Path

from ..sources.commits import HASH, NAME, install, subject
from ..sources.storage import instant


def git(path, *args, public=False, missing_ok=False):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0")
    if public:
        # Anonymous HTTPS only. No personal URL rewriting, credential helpers or askpass.
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GCM_INTERACTIVE="Never")
        env.pop("SSH_ASKPASS", None)
    result = subprocess.run(
        ["git", "--no-pager", "-C", str(path), *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=45,
        env=env,
    )
    if missing_ok and result.returncode == 1:
        return ""
    if result.returncode:
        raise ValueError("Could not read configured Git history")
    return result.stdout.decode("utf-8", errors="replace")


def history(repo, path, tip, origin):
    if not HASH.fullmatch(tip):
        raise ValueError("Invalid Git tip")
    public = origin == "public"
    me = "" if public else git(path, "config", "--get", "user.email", missing_ok=True).strip().casefold()
    log = git(
        path,
        "log",
        "--no-show-signature",
        "--no-patch",
        "--encoding=UTF-8",
        "--format=%H%x00%aI%x00%cI%x00%ae%x00%s",
        "-z",
        tip,
        "--",
        public=public,
    )
    parts = log.removesuffix("\0").split("\0")
    if len(parts) % 5 or parts[0] != tip:
        raise ValueError("Incomplete Git history")
    rows = []
    for i in range(0, len(parts), 5):
        sha, authored, committed, email, title = parts[i : i + 5]
        rows.append(
            dict(
                repo=repo,
                sha=sha,
                authored_at=instant(authored),
                committed_at=instant(committed),
                mine=(email.casefold() == me) if me else None,
                subject=subject(title),
                origin=origin,
            )
        )
    return rows


def import_local(directory: Path, repo: Path, alias: str):
    """Import the current HEAD of a trusted checkout. Preserve other aliases."""

    from ..mcp_common import connect_read_only
    from ..sources.storage import now

    path = directory / "commits.sqlite"
    if not NAME.fullmatch(alias) or not (repo / ".git").exists():
        raise ValueError("Expected a repository root and a short alias")
    checked = now()
    tip = git(repo, "rev-parse", "--verify", "HEAD^{commit}").strip()
    rows = history(alias, repo, tip, "local")
    if path.is_file():
        with closing(connect_read_only(path)) as db:
            for r in db.execute("SELECT * FROM commits WHERE repo != ?", (alias,)):
                item = dict(r)
                if item["mine"] is not None:
                    item["mine"] = bool(item["mine"])
                rows.append(item)
    return install(path, rows, checked)
