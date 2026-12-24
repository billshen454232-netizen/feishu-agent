"""Deterministic time-text → Unix timestamp conversion for planner output.

The planner must not do timezone arithmetic itself: it writes the time it read
from the user (preferably ``YYYY-MM-DDTHH:MM``), and this module converts it in
Beijing time (UTC+8, all test servers use it). Ambiguous inputs — no hour,
unknown format, impossible dates — raise :class:`TimeTextError` so the plan is
rejected/clarified instead of guessed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

BEIJING = timezone(timedelta(hours=8), "Asia/Shanghai")

_TIMESTAMP_PATTERN = re.compile(r"[0-9]{9,12}")
_DATE_PATTERN = re.compile(
    r"^(?:(?P<year>\d{4})\s*[-/.年]\s*)?(?P<month>\d{1,2})\s*[-/.月]\s*(?P<day>\d{1,2})\s*[日号]?"
)
_PERIOD_PATTERN = re.compile(r"^(?P<period>凌晨|早上|上午|中午|下午|晚上)")
_CLOCK_PATTERN = re.compile(
    r"^(?P<hour>\d{1,2})\s*(?:[:：]\s*(?P<minute>\d{1,2})(?:\s*[:：]\s*(?P<second>\d{1,2}))?|点\s*(?:(?P<half>半)|(?P<cn_minute>\d{1,2})\s*分?)?|时\s*(?:(?P<h_minute>\d{1,2})\s*分?)?)"
)


class TimeTextError(ValueError):
    """The text cannot be converted to a timestamp without guessing."""


@dataclass(frozen=True)
class ConvertedTime:
    timestamp: int
    display: str  # "2026-11-07 10:00 北京时间"


_CN_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "壹": 1, "二": 2, "两": 2, "俩": 2,
    "貮": 2, "三": 3, "叁": 3, "四": 4, "肆": 4, "五": 5, "伍": 5,
    "六": 6, "陆": 6, "七": 7, "柒": 7, "八": 8, "捌": 8, "九": 9, "玖": 9,
}
_CN_UNITS = {"十": 10, "拾": 10, "百": 100, "佰": 100, "千": 1000, "仟": 1000}
_CN_NUMBER = "零〇一壹二两俩貮三叁四肆五伍六陆七柒八捌九玖十拾百佰千仟"
_DURATION_COMPONENT = re.compile(
    rf"(?:(?P<half>半)(?: *(?P<half_ge>个))? *|"
    rf"(?P<number>[0-9]{{1,8}}(?:\.[0-9]+)?|[{_CN_NUMBER}]+) *(?P<ge>个)? *(?P<inner_half>半)? *)"
    r"(?P<unit>天|小时|时|刻钟|分钟|分|秒钟|秒|d|h|m|s)",
    re.IGNORECASE | re.ASCII,
)
_DURATION_UNITS = ((86400, "天"), (3600, "小时"), (60, "分"), (1, "秒"))
_DURATION_LIMIT = Decimal(99_999_999)
_UNIT_INFO = {
    "天": (4, Decimal(86400)), "d": (4, Decimal(86400)),
    "小时": (3, Decimal(3600)), "时": (3, Decimal(3600)), "h": (3, Decimal(3600)),
    "分钟": (2, Decimal(60)), "分": (2, Decimal(60)), "m": (2, Decimal(60)),
    "刻钟": (2, Decimal(900)),
    "秒钟": (1, Decimal(1)), "秒": (1, Decimal(1)), "s": (1, Decimal(1)),
}


def _parse_chinese_number(token: str) -> int:
    if not token or any(char not in _CN_DIGITS and char not in _CN_UNITS for char in token):
        raise ValueError
    if all(char in _CN_DIGITS for char in token):
        return int("".join(str(_CN_DIGITS[char]) for char in token))
    total = section = number = 0
    previous_unit = 10_000
    seen_units = set()
    for char in token:
        if char in _CN_DIGITS:
            number = number * 10 + _CN_DIGITS[char]
            continue
        unit = _CN_UNITS[char]
        if unit >= previous_unit or unit in seen_units:
            raise ValueError
        seen_units.add(unit)
        section += (number or 1) * unit
        number = 0
        previous_unit = unit
    return total + section + number


def _parse_duration_number(token: str) -> Decimal:
    if token[0].isascii() and token[0].isdigit():
        try:
            return Decimal(token)
        except InvalidOperation as exc:
            raise ValueError from exc
    return Decimal(_parse_chinese_number(token))


def parse_duration_seconds(text: str) -> int:
    """Accept ordered, non-repeating duration units and common Chinese wording."""
    raw = text.strip(" ") if isinstance(text, str) else ""
    if re.fullmatch(r"[0-9]{1,8}", raw):
        return int(raw)
    if not raw or len(raw) > 128:
        raise TimeTextError("请提供非负整数秒或明确的时长，如 1天10小时、10分钟。")

    position = 0
    last_rank = 5
    seen_ranks: set[int] = set()
    total = Decimal(0)
    try:
        while position < len(raw):
            while position < len(raw) and raw[position] == " ":
                position += 1
            if position >= len(raw):
                break
            if raw[position] == "零":
                connector_position = position + 1
                while connector_position < len(raw) and raw[connector_position] == " ":
                    connector_position += 1
                connector = _DURATION_COMPONENT.match(raw, connector_position)
                if connector is not None:
                    connector_rank = _UNIT_INFO[connector.group("unit").lower()][0]
                    if connector_rank < last_rank and connector_rank not in seen_ranks:
                        position = connector_position
            match = _DURATION_COMPONENT.match(raw, position)
            if match is None:
                raise ValueError
            unit = match.group("unit").lower()
            rank, scale = _UNIT_INFO[unit]
            if rank >= last_rank or rank in seen_ranks:
                raise ValueError
            number = Decimal("0.5") if match.group("half") else _parse_duration_number(match.group("number"))
            if match.group("inner_half"):
                if match.group("ge") is None or number != number.to_integral_value():
                    raise ValueError
                number += Decimal("0.5")
            position = match.end()
            if position < len(raw) and raw[position] == "半":
                following = _DURATION_COMPONENT.match(raw, position)
                if following is None:
                    if number != number.to_integral_value() or match.group("half"):
                        raise ValueError
                    number += Decimal("0.5")
                    position += 1
            total += number * scale
            last_rank = rank
            seen_ranks.add(rank)
    except (KeyError, ValueError, InvalidOperation):
        raise TimeTextError("请提供非负整数秒或明确的时长，如 1天10小时、10分钟。")

    if total != total.to_integral_value():
        raise TimeTextError("时长必须换算为整数秒。")
    if total > _DURATION_LIMIT:
        raise TimeTextError("时长不能超过 99999999 秒。")
    return int(total)


def duration_parts(seconds: int) -> tuple[int, ...]:
    parts = []
    for unit, _ in _DURATION_UNITS:
        value, seconds = divmod(seconds, unit)
        parts.append(value)
    return tuple(parts)


def format_duration(seconds: int) -> str:
    return "".join(f"{value}{label}" for value, (_, label) in zip(duration_parts(seconds), _DURATION_UNITS)
                   if value) or "0秒"


def parse_time_text(text: str, *, now: datetime | None = None) -> ConvertedTime:
    """Convert a Beijing-time text (or an existing Unix timestamp) to a timestamp.

    Accepted: ``2026-11-07T10:00``, ``2026-11-07 10:00:00``, ``2026/11/7 10:00``,
    ``2026.11.7 10点``, ``2026年11月7日10点30分``, ``2026年11月7号 下午3点``,
    ``11月7号10点半`` (year defaults to the current Beijing year),
    ``今天 18:00`` / ``明天10点`` (relative to the Beijing date), and plain 9–12 digit
    timestamps (returned unchanged).
    """
    raw = (text or "").strip()
    if _TIMESTAMP_PATTERN.fullmatch(raw):
        timestamp = int(raw)
        return ConvertedTime(timestamp, _display(timestamp))

    rest = raw.replace("T", " ", 1) if re.match(r"^\d{4}-\d{1,2}-\d{1,2}T", raw) else raw
    current = (now or datetime.now(BEIJING)).astimezone(BEIJING)
    relative_days = {"今天": 0, "明天": 1, "后天": 2}
    if rest[:2] in relative_days:
        date = current.date() + timedelta(days=relative_days[rest[:2]])
        year, month, day = date.year, date.month, date.day
        rest = rest[2:]
    else:
        date_match = _DATE_PATTERN.match(rest)
        if date_match is None:
            raise TimeTextError("无法识别的日期：{!r}".format(raw))
        year = int(date_match.group("year") or current.year)
        month = int(date_match.group("month"))
        day = int(date_match.group("day"))
        rest = rest[date_match.end():]

    rest = rest.strip().lstrip(",，").strip()
    period = ""
    period_match = _PERIOD_PATTERN.match(rest)
    if period_match:
        period = period_match.group("period")
        rest = rest[period_match.end():].strip()
    clock_match = _CLOCK_PATTERN.match(rest)
    if clock_match is None:
        raise TimeTextError("缺少具体时刻（如 10点 / 10:00）：{!r}".format(raw))
    trailing = rest[clock_match.end():].strip()
    if trailing and trailing not in {"整", "钟", "北京时间", "(北京时间)", "（北京时间）"}:
        raise TimeTextError("时间文本含无法识别的内容 {!r}：{!r}".format(trailing, raw))

    hour = int(clock_match.group("hour"))
    minute_text = clock_match.group("minute") or clock_match.group("cn_minute") or clock_match.group("h_minute")
    minute = 30 if clock_match.group("half") else int(minute_text or 0)
    second = int(clock_match.group("second") or 0)
    if period in {"下午", "晚上"} and hour < 12:
        hour += 12
    elif period == "中午" and hour < 11:
        hour += 12
    elif period == "凌晨" and hour == 12:
        hour = 0

    try:
        moment = datetime(year, month, day, hour, minute, second, tzinfo=BEIJING)
    except ValueError as exc:
        raise TimeTextError("日期或时刻不存在：{!r}".format(raw)) from exc
    timestamp = int(moment.timestamp())
    return ConvertedTime(timestamp, _display(timestamp))


def _display(timestamp: int) -> str:
    return "{} 北京时间".format(datetime.fromtimestamp(timestamp, BEIJING).strftime("%Y-%m-%d %H:%M"))
