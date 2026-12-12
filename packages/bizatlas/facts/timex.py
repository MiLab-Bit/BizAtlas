"""Offset-preserving Chinese date parsing with explicit precision and validity."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

DIGITS = {"〇": 0, "零": 0, "○": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
          "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def chinese_number(text: str) -> int | None:
    if not text:
        return None
    if all(ch in DIGITS for ch in text):
        # Years are digit-wise; 十日 is handled by the branch below.
        value = 0
        for ch in text:
            value = value * 10 + DIGITS[ch]
        return value
    total = 0
    current = 0
    used = False
    for ch in text:
        if ch in DIGITS:
            current = DIGITS[ch]
            used = True
        elif ch == "十":
            total += (current or 1) * 10
            current = 0
            used = True
        else:
            return None
    return total + current if used else None


@dataclass(frozen=True)
class DateSpan:
    start: int
    end: int
    text: str
    value: str | None
    precision: str
    valid: bool
    error: str | None = None

    @property
    def span(self):
        return [self.start, self.end]


YEAR = r"(?:\d{4}|[〇零○一二三四五六七八九]{4})"
MONTH = r"(?:\d{1,2}|[一二三四五六七八九十]{1,3})"
DAY = r"(?:\d{1,2}|[一二三四五六七八九十]{1,3})"
DATE_RE = re.compile(
    rf"(?P<year>{YEAR})\s*年\s*(?P<month>{MONTH})\s*月(?:\s*(?P<day>{DAY})\s*日)?"
)
ISO_RE = re.compile(r"(?<!\d)(?P<year>\d{4})-(?P<month>\d{1,2})-(?P<day>\d{1,2})(?!\d)")


def parse_number(raw: str) -> int | None:
    return int(raw) if raw.isdigit() else chinese_number(raw)


def make_date(match, text):
    year = parse_number(match.group("year"))
    month = parse_number(match.group("month"))
    day_raw = match.groupdict().get("day")
    day = parse_number(day_raw) if day_raw else None
    precision = "day" if day is not None else "month"
    value = None
    error = None
    if year is None or month is None or (day_raw and day is None):
        error = "unparseable_number"
    else:
        try:
            if day is None:
                if not 1 <= month <= 12:
                    raise ValueError("month")
                value = f"{year:04d}-{month:02d}"
            else:
                value = date(year, month, day).isoformat()
        except ValueError:
            error = "impossible_date"
    return DateSpan(match.start(), match.end(), text[match.start():match.end()], value, precision, not error, error)


def find_dates(text: str):
    found = [make_date(m, text) for m in DATE_RE.finditer(text)]
    found += [make_date(m, text) for m in ISO_RE.finditer(text)]
    # ISO dates do not match the Chinese-year expression, but retain generic overlap protection.
    result = []
    for item in sorted(found, key=lambda d: (d.start, -(d.end - d.start))):
        if any(item.start < x.end and x.start < item.end for x in result):
            continue
        result.append(item)
    return result


def normalize_publication_date(document):
    value = document.get("published_at")
    if not value:
        return {"value": None, "source": "unavailable", "span": None}
    return {"value": value, "source": "source_metadata", "span": None}
