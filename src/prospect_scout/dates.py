"""Find the date of a signal in its page text, deterministically (no LLM).

Blog and news pages put a date line next to each post, either above the heading or between
the heading and the text. So for a verified quote we look at the dates in the quote itself
and within WINDOW characters on either side, and take the one closest to the quote.
A date inside the quote wins (distance 0); on a tie, the date before the quote wins.

Formats (English and Swedish month names, full or abbreviated, any case):
    2025-03-14         14 March 2025      March 14, 2025      March 14th 2025
    31st of March 2025 14 mars 2025       mars 2025           March 2025 (-> the 1st)
Bare years ("2025") are ignored: too many prices and copyright lines look like that.
"""

import datetime as dt
import re

WINDOW = 200  # characters on each side of the quote

_MONTHS = {
    "january": 1, "jan": 1, "januari": 1,
    "february": 2, "feb": 2, "februari": 2,
    "march": 3, "mar": 3, "mars": 3,
    "april": 4, "apr": 4,
    "may": 5, "maj": 5,
    "june": 6, "jun": 6, "juni": 6,
    "july": 7, "jul": 7, "juli": 7,
    "august": 8, "aug": 8, "augusti": 8,
    "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oct": 10, "oktober": 10, "okt": 10,
    "november": 11, "nov": 11,
    "december": 12, "dec": 12,
}  # fmt: skip
_MONTH = "(?P<month>" + "|".join(sorted(_MONTHS, key=len, reverse=True)) + r")\.?"
_DAY = r"(?P<day>[0-3]?\d)(?:st|nd|rd|th|:e|:a)?"
_OF = r"(?:\s+of)?"
_YEAR = r"(?P<year>(?:19|20)\d\d)"

_PATTERNS = [
    re.compile(rf"(?<!\d){_YEAR}-(?P<mnum>[01]\d)-(?P<day>[0-3]\d)(?!\d)"),  # 2025-03-14
    re.compile(rf"(?<![\w]){_DAY}\.?{_OF}\s+{_MONTH},?\s+{_YEAR}(?!\d)", re.I),  # 14 March 2025
    re.compile(rf"(?<![\w]){_MONTH}\s+{_DAY},?\s+{_YEAR}(?!\d)", re.I),  # March 14, 2025
    re.compile(rf"(?<![\w]){_MONTH}\s+{_YEAR}(?!\d)", re.I),  # March 2025
]


def find_dates(text: str) -> list[tuple[int, int, dt.date]]:
    """Every date in `text` as (start, end, date). Overlapping matches keep the most specific one."""
    found: list[tuple[int, int, dt.date]] = []
    for pattern in _PATTERNS:  # most specific first
        for m in pattern.finditer(text):
            if any(m.start() < e and s < m.end() for s, e, _ in found):
                continue  # e.g. "March 2025" inside "14 March 2025"
            parts = m.groupdict()
            month = int(parts["mnum"]) if parts.get("mnum") else _MONTHS[parts["month"].lower()]
            try:
                day = dt.date(int(parts["year"]), month, int(parts.get("day") or 1))
            except ValueError:  # 2025-02-30, 45 March 2025
                continue
            found.append((m.start(), m.end(), day))
    return sorted(found, key=lambda f: f[0])


def find_date(text: str, quote: str, window: int = WINDOW) -> dt.date | None:
    """The date closest to the first occurrence of `quote` in `text`, or None.

    `text` and `quote` should be normalized the same way (verify.normalize)."""
    start = text.find(quote)
    if start < 0 or not quote:
        return None
    end = start + len(quote)
    best: tuple[int, int, dt.date] | None = None  # (distance, side, date); side 0 = before
    for s, e, day in find_dates(text):
        if e <= start:
            key = (start - e, 0, day)
        elif s >= end:
            key = (s - end, 1, day)
        else:
            key = (0, 0, day)  # inside or overlapping the quote
        if key[0] <= window and (best is None or key[:2] < best[:2]):
            best = key
    return best[2] if best else None
