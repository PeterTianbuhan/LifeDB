"""One hour of timeline, written as short Chinese Markdown for the client (or a person) to read."""
from __future__ import annotations

import math
import re
from datetime import date as calendar_date, datetime
from typing import Optional

from .processor import Processor
from .store import read_json

STAY_RADIUS_M = 150
STAY_MIN_MS = 5 * 60_000
STILL_STD = 0.3
MOVING_STD = 1.0
AMOUNT_RE = re.compile(r"[¥￥]\s*(\d[\d,]*(?:\.\d{1,2})?)|人民币\s*(\d[\d,]*(?:\.\d{1,2})?)|(\d[\d,]*(?:\.\d{1,2})?)\s*元")
INCOME_RE = re.compile(r"收款|到账|收入|入账|存入|退款|已收")
SPEND_RE = re.compile(r"支付|付款|消费|扣款|支出|转出|还款")


def notice_amount(text: str) -> Optional[str]:
    match = AMOUNT_RE.search(text)
    if not match:
        return None
    return "¥" + next(group for group in match.groups() if group).replace(",", "")


def notice_direction(text: str) -> str:
    if INCOME_RE.search(text):
        return "收入"
    if SPEND_RE.search(text):
        return "支出"
    return ""


def day_timeline(processor: Processor, date: str) -> dict:
    """A bounded index of available hours. Detail remains behind the existing read route."""
    if calendar_date.fromisoformat(date).isoformat() != date:
        raise ValueError("date must be YYYY-MM-DD")
    items = []
    for hour in range(24):
        key = f"{hour:02d}"
        events = processor.hour_events(date, key)
        if not events:
            continue
        start, end = processor.hour_range_ms(date, key)
        minutes = {e["t"] // 60_000 for e in events if e.get("type") == "motion" and start <= e["t"] < end}
        items.append({
            "since": datetime.fromtimestamp(start / 1000, processor.tz).isoformat(),
            "until": datetime.fromtimestamp(end / 1000, processor.tz).isoformat(),
            "recorded_minutes": len(minutes),
            "speech_lines": sum(e.get("type") == "speech" for e in events),
            "notice_count": sum(e.get("type") == "payment_notice" for e in events),
            "marks": sum(e.get("type") == "mark" for e in events),
            "detail_path": f"/v1/hours/{date}/{key}",
        })
    return {"date": date, "timezone": str(processor.tz), "items": items,
            "as_of": datetime.now(processor.tz).isoformat(timespec="seconds")}


def haversine_m(a: dict, b: dict) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (a["lat"], a["lon"], b["lat"], b["lon"]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6_371_000 * math.asin(math.sqrt(h))


class HourBundle:
    def __init__(self, processor: Processor, date: str, hour: str):
        self.processor = processor
        self.date = date
        self.hour = hour
        self.start_ms, self.end_ms = processor.hour_range_ms(date, hour)
        self.events = processor.hour_events(date, hour)
        self.places = read_json(processor.store.places_file, [])
        previous = datetime.fromtimestamp((self.start_ms - 1) / 1000, processor.tz)
        self.previous_events = processor.hour_events(previous.strftime("%Y-%m-%d"), previous.strftime("%H"))

    def has_data(self) -> bool:
        return bool(self.events)

    # ---- formatting helpers ------------------------------------------------------------------

    def clock(self, t_ms: int) -> str:
        return datetime.fromtimestamp(t_ms / 1000, self.processor.tz).strftime("%H:%M")

    def of(self, kind: str, events: Optional[list] = None) -> list[dict]:
        return [e for e in (self.events if events is None else events) if e.get("type") == kind]

    def place_name(self, fix: dict) -> str:
        best = None
        for place in self.places:
            distance = haversine_m(fix, place)
            if distance <= place.get("radius_m", STAY_RADIUS_M) and (best is None or distance < best[0]):
                best = (distance, place["name"])
        if best:
            return best[1]
        return f"坐标 {fix['lat']:.5f}, {fix['lon']:.5f}"

    # ---- sections ----------------------------------------------------------------------------

    def where(self) -> list[str]:
        fixes = [e for e in self.of("location") if e.get("acc", 0) <= 200]
        before = [e for e in self.of("location", self.previous_events) if e.get("acc", 0) <= 200]
        if before:
            fixes.insert(0, {**before[-1], "t": self.start_ms})
        if not fixes:
            return ["- 没有定位数据"]

        clusters: list[list[dict]] = []
        for fix in fixes:
            if clusters and haversine_m(clusters[-1][0], fix) <= STAY_RADIUS_M:
                clusters[-1].append(fix)
            else:
                clusters.append([fix])

        lines: list[str] = []
        move_from: Optional[int] = None
        move_distance = 0.0
        for index, cluster in enumerate(clusters):
            start = max(cluster[0]["t"], self.start_ms)
            end = clusters[index + 1][0]["t"] if index + 1 < len(clusters) else self.end_ms
            is_last = index + 1 == len(clusters)
            if end - start >= STAY_MIN_MS or (is_last and move_from is None):
                if move_from is not None:
                    lines.append(f"- {self.clock(move_from)}–{self.clock(start)} 移动约 {move_distance / 1000:.1f} 公里")
                    move_from, move_distance = None, 0.0
                lines.append(f"- {self.clock(start)}–{self.clock(min(end, self.end_ms))} 在{self.place_name(cluster[0])}")
            else:
                if move_from is None:
                    move_from = start
                if index + 1 < len(clusters):
                    move_distance += haversine_m(cluster[0], clusters[index + 1][0])
        if move_from is not None:
            lines.append(f"- {self.clock(move_from)} 起在移动，约 {move_distance / 1000:.1f} 公里")
        return lines

    def body(self) -> list[str]:
        lines: list[str] = []
        steps = self.steps()
        if steps is not None:
            lines.append(f"- 步数约 {steps}")
        minutes = self.of("motion")
        if minutes:
            still = sum(1 for e in minutes if e.get("std", 0) < STILL_STD)
            moving = sum(1 for e in minutes if e.get("std", 0) >= MOVING_STD)
            light = len(minutes) - still - moving
            lines.append(f"- 手机静止 {still} 分钟 · 轻微晃动 {light} 分钟 · 走动 {moving} 分钟")
        return lines or ["- 没有数据"]

    def steps(self) -> Optional[int]:
        totals = [e["total"] for e in self.of("steps") if isinstance(e.get("total"), (int, float))]
        previous = [e["total"] for e in self.of("steps", self.previous_events) if isinstance(e.get("total"), (int, float))]
        if previous:
            totals.insert(0, previous[-1])
        if len(totals) < 2:
            return None
        count = 0
        for before, after in zip(totals, totals[1:]):
            count += after - before if after >= before else after  # counter resets on reboot
        return int(count)

    def phone(self) -> list[str]:
        lines: list[str] = []
        screen = [e for e in self.of("screen") if e.get("state") in ("on", "off")]
        if screen:
            on_count = sum(1 for e in screen if e["state"] == "on")
            on_ms = 0
            on_since: Optional[int] = self.start_ms if screen[0]["state"] == "off" else None
            for event in screen:
                if event["state"] == "on" and on_since is None:
                    on_since = event["t"]
                elif event["state"] == "off" and on_since is not None:
                    on_ms += event["t"] - on_since
                    on_since = None
            if on_since is not None:
                on_ms += min(self.end_ms, int(datetime.now().timestamp() * 1000)) - on_since
            lines.append(f"- 屏幕亮了 {on_count} 次，共约 {round(on_ms / 60_000)} 分钟")
        battery = self.of("battery")
        if battery:
            charging = any(e.get("charging") for e in battery)
            lines.append(f"- 电量 {battery[0]['percent']}% → {battery[-1]['percent']}%" + ("，充过电" if charging else "，没有充电"))
        return lines or ["- 没有数据"]

    def heard(self) -> list[str]:
        speech = self.of("speech")
        if not speech:
            return ["- 没有转写出的内容"]
        return [f"- {self.clock(e['t'])} {e['text']}" for e in speech]

    def money(self) -> list[str]:
        lines = []
        for event in self.of("payment_notice"):
            title = event.get("title", "")
            text = " ".join(part for part in (title if title != event.get("app") else "", event.get("text", "")) if part)
            head = " ".join(part for part in (self.clock(event["t"]), event.get("app", ""),
                                               notice_direction(text), notice_amount(text) or "") if part)
            lines.append(f"- {head}：{text}")
        return lines

    def marks(self) -> list[str]:
        return [f"- {self.clock(e['t'])}" for e in self.of("mark")]

    def recording(self) -> list[str]:
        lines: list[str] = []
        minutes = len({e["t"] // 60_000 for e in self.of("motion")})
        lines.append(f"- 有记录的分钟数 {minutes}/60")
        sound = self.of("sound")
        if sound:
            if any("speech" in e for e in sound):  # phones from 2.4.0 detect speech themselves
                lines.append(f"- 手机听到有人说话的时间约 {sum(e.get('speech', 0) for e in sound):.1f} 分钟")
            else:
                lines.append(f"- 有声音被录下的时间约 {sum(e.get('kept', 0) for e in sound):.1f} 分钟")
        for event in self.of("microphone"):
            if event.get("state") != "ok":
                lines.append(f"- {self.clock(event['t'])} 麦克风异常（{event.get('state')}）")
        for event in self.of("service_start"):
            lines.append(f"- {self.clock(event['t'])} 开始记录" + ("（系统重启后）" if event.get("restarted") else ""))
        for event in self.of("service_stop"):
            reason = {"user": "你停止了记录", "destroyed": "记录被系统结束"}.get(event.get("reason"), "记录结束")
            lines.append(f"- {self.clock(event['t'])} {reason}")
        pending = self.processor.untranscribed_count()
        if pending:
            lines.append(f"- 还有 {pending} 段录音等待转写")
        return lines

    def markdown(self) -> str:
        parts = [f"# {self.date} {self.hour}:00–{int(self.hour) + 1:02d}:00", ""]
        sections = [
            ("在哪", self.where()),
            ("身体", self.body()),
            ("手机", self.phone()),
            ("听到的（环境录音转写）", self.heard()),
        ]
        money = self.money()
        if money:
            sections.append(("花钱和订单（手机通知）", money))
        marks = self.marks()
        if marks:
            sections.append(("你标记的时刻", marks))
        sections.append(("记录情况", self.recording()))
        for title, lines in sections:
            parts.append(f"## {title}")
            parts.extend(lines)
            parts.append("")
        return "\n".join(parts)
