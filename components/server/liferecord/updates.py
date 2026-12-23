"""Read-only releases. The phone can check a version but can never publish one."""
import hashlib
import hmac
import json
from pathlib import Path
import re
import time

from . import defaults

MAX_APK = 64 * 1024 * 1024
HEADERS = {"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer",
           "X-Content-Type-Options": "nosniff"}


def latest(folder: Path):
    """An incomplete or invalid release must not interrupt heartbeat ingestion."""
    try:
        source = json.loads((folder / "latest.json").read_bytes())
        sha, size = source["sha256"], source["size"]
        name, code = source["version_name"], source["version_code"]
        if (source["package"] != defaults.ANDROID_PACKAGE
                or not re.fullmatch("[0-9a-f]{64}", sha)
                or type(size) is not int or not 0 < size <= MAX_APK
                or not re.fullmatch(r"\d{1,6}\.\d{1,6}\.\d{1,6}", name, re.ASCII)
                or type(code) is not int or not 0 < code < 2**31):
            return None
        path = folder / (sha + ".apk")
        if path.is_symlink() or not path.is_file() or path.stat().st_size != size:
            return None
        return {"version_name": name, "version_code": code, "sha256": sha, "size": size}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _valid_link(folder, link, sha):
    """A brief browser handoff for the installed version that predates the updater."""
    if not re.fullmatch(r"[a-zA-Z0-9_-]{32,64}", link):
        return False
    try:
        ticket = json.loads((folder / "install.json").read_bytes())
        return (ticket["apk"] == sha and time.time() < ticket["expires"]
                and hmac.compare_digest(ticket["hash"], hashlib.sha256(link.encode()).hexdigest()))
    except (OSError, ValueError, KeyError, TypeError):
        return False


def serve(handler, config, parts):
    folder = config.releases
    browser = len(parts) == 3 and parts[0] == "install" and parts[2] == "liferecord.apk"
    if not browser and not handler._auth(config.upload_token):
        return

    def missing():
        handler._send(404, {"error": "update unavailable"}, headers=HEADERS)

    release = latest(folder)
    if not release:
        return missing()
    sha = release["sha256"]
    if not parts:
        return handler._send(200, release, headers=HEADERS)
    if browser:
        if not _valid_link(folder, parts[1], sha):
            return missing()
    elif parts != [sha + ".apk"]:
        return missing()
    try:
        data = (folder / (sha + ".apk")).read_bytes()
    except OSError:
        return missing()
    if len(data) != release["size"] or hashlib.sha256(data).hexdigest() != sha:
        return missing()
    return handler._send(200, data, "application/vnd.android.package-archive",
                         headers={**HEADERS, "Content-Disposition": 'attachment; filename="liferecord.apk"'})
