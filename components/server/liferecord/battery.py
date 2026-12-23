"""How fast the battery drains with the screen off, per recording mode.

The phone logs a battery event each time the percentage changes, plus screen on/off and which
audio mode it started in. Between two consecutive battery events where the screen stayed off,
the phone was not charging and recording ran in one mode, the drop over the elapsed time is a
clean sample of "this app plus an idle phone". Screen-on time is left out because it swamps
everything else.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from .processor import Processor

MODE_NAMES = {"gate": "只录人声（旧版）", "all": "全程录音（旧版）",
              "low": "低音质", "high": "高音质", "off": "不录音"}
MAX_GAP_MS = 6 * 3600_000


def samples(events: list[dict]) -> list[dict]:
    """Clean screen-off intervals: {"mode", "start", "end", "drop"}."""
    out: list[dict] = []
    screen_on = None          # unknown until the first screen event
    mode = None               # unknown until the first service_start
    recording = False
    previous = None           # last battery event, if the interval since is still clean
    for event in sorted(events, key=lambda e: e.get("t", 0)):
        kind = event.get("type")
        if kind == "service_start":
            recording, mode, previous = True, event.get("audio_quality", event.get("audio_mode", "gate")), None
        elif kind == "audio_change" and recording and event.get("audio_quality") in ("off", "low", "high"):
            mode, previous = event["audio_quality"], None
        elif kind == "service_stop":
            recording, previous = False, None
        elif kind == "screen" and event.get("state") in ("on", "off"):
            screen_on = event["state"] == "on"
            if screen_on:
                previous = None
        elif kind == "battery":
            usable = recording and screen_on is False and not event.get("charging")
            if usable and previous is not None and event["t"] - previous["t"] <= MAX_GAP_MS \
                    and previous["percent"] >= event["percent"]:
                out.append({"mode": mode, "start": previous["t"], "end": event["t"],
                            "drop": previous["percent"] - event["percent"]})
            previous = event if usable else None
    return out


def report(processor: Processor, days: int = 7) -> str:
    today = datetime.now(processor.tz).date()
    events: list[dict] = []
    for back in range(days, -1, -1):
        date = (today - timedelta(days=back)).isoformat()
        for hour in range(24):
            events.extend(processor.hour_events(date, f"{hour:02d}"))
    by_mode: dict[str, dict] = {}
    by_day: dict[tuple[str, str], dict] = {}
    for sample in samples(events):
        hours = (sample["end"] - sample["start"]) / 3600_000
        day = datetime.fromtimestamp(sample["start"] / 1000, processor.tz).strftime("%m-%d")
        for bucket in (by_mode.setdefault(sample["mode"], {"hours": 0.0, "drop": 0}),
                       by_day.setdefault((day, sample["mode"]), {"hours": 0.0, "drop": 0})):
            bucket["hours"] += hours
            bucket["drop"] += sample["drop"]

    lines = [f"# 息屏耗电（最近 {days} 天）", "",
             "只算屏幕关着、没充电、在记录的时间。每小时掉多少电 = 这段时间掉的电 ÷ 时长。", ""]
    if not by_mode:
        lines.append("还没有足够的数据：需要一段屏幕关着、没充电的时间，电量至少掉了两格。")
        return "\n".join(lines) + "\n"
    lines += ["| 录音方式 | 息屏时长 | 掉电 | 每小时 |", "|---|---|---|---|"]
    for mode, bucket in sorted(by_mode.items()):
        rate = bucket["drop"] / bucket["hours"] if bucket["hours"] else 0
        lines.append(f"| {MODE_NAMES.get(mode, mode)} | {bucket['hours']:.1f} 小时 | {bucket['drop']}% | {rate:.2f}%/小时 |")
    lines += ["", "按天：", ""]
    for (day, mode), bucket in sorted(by_day.items()):
        rate = bucket["drop"] / bucket["hours"] if bucket["hours"] else 0
        lines.append(f"- {day} {MODE_NAMES.get(mode, mode)}：{bucket['hours']:.1f} 小时，{rate:.2f}%/小时")
    lines += ["", "息屏少于 5 小时的数字不太可靠：电量是按整 1% 记的。"]
    return "\n".join(lines) + "\n"
