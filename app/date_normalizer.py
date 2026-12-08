"""Deterministic DOB normalization for voice / typed caller input.

Returns canonical MM-DD-YYYY only when unambiguous and calendar-valid.
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Literal

Status = Literal["valid", "ambiguous", "invalid"]

_MONTHS: dict[str, int] = {
    "january": 1,
    "jan": 1,
    "february": 2,
    "feb": 2,
    "march": 3,
    "mar": 3,
    "april": 4,
    "apr": 4,
    "may": 5,
    "june": 6,
    "jun": 6,
    "july": 7,
    "jul": 7,
    "august": 8,
    "aug": 8,
    "september": 9,
    "sept": 9,
    "sep": 9,
    "october": 10,
    "oct": 10,
    "november": 11,
    "nov": 11,
    "december": 12,
    "dec": 12,
}

_ONES: dict[str, int] = {
    "zero": 0,
    "oh": 0,
    "o": 0,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
    "sixteen": 16,
    "seventeen": 17,
    "eighteen": 18,
    "nineteen": 19,
}

_TENS: dict[str, int] = {
    "twenty": 20,
    "thirty": 30,
    "forty": 40,
    "fifty": 50,
    "sixty": 60,
    "seventy": 70,
    "eighty": 80,
    "ninety": 90,
}

_ORDINAL_WORDS: dict[str, int] = {
    "first": 1,
    "second": 2,
    "third": 3,
    "fourth": 4,
    "fifth": 5,
    "sixth": 6,
    "seventh": 7,
    "eighth": 8,
    "ninth": 9,
    "tenth": 10,
    "eleventh": 11,
    "twelfth": 12,
    "thirteenth": 13,
    "fourteenth": 14,
    "fifteenth": 15,
    "sixteenth": 16,
    "seventeenth": 17,
    "eighteenth": 18,
    "nineteenth": 19,
    "twentieth": 20,
    "thirtieth": 30,
}


@dataclass
class DateParseResult:
    status: Status
    normalized: str | None = None
    spoken: str | None = None
    reason: str = ""
    alternatives: list[str] = field(default_factory=list)


def _strip_ordinal_suffix(token: str) -> str:
    return re.sub(r"(?i)(\d+)(st|nd|rd|th)\b", r"\1", token)


def _preprocess(raw: str) -> str:
    text = (raw or "").strip().lower()
    # Keep numeric date separators: 22.10.2003 / 22/10/2003 → 22-10-2003
    text = re.sub(r"(?<=\d)[./](?=\d)", "-", text)
    text = text.replace(",", " ").replace(".", " ")
    text = text.replace("/", "-").replace("\\", "-")
    text = re.sub(r"\s+of\s+", " ", text)
    text = _strip_ordinal_suffix(text)
    # Keep numeric separators; turn word hyphens into spaces (twenty-second).
    text = re.sub(r"(?<=[a-z])-(?=[a-z])", " ", text)
    text = re.sub(r"[^a-z0-9\-\s]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    # Spaced numeric dates: "22 10 2003" → "22-10-2003" (DD MM YYYY / MM DD YYYY)
    text = re.sub(r"\b(\d{1,2})\s+(\d{1,2})\s+(\d{4})\b", r"\1-\2-\3", text)
    # Voice ASR can duplicate the month when the caller restarts:
    # "July July fifth two thousand three". Collapse only repeated month
    # names so meaningful repeated number words are left untouched.
    tokens = text.split()
    deduped: list[str] = []
    for token in tokens:
        if deduped and token in _MONTHS and token == deduped[-1]:
            continue
        deduped.append(token)
    text = " ".join(deduped)
    return text


def _parse_spoken_number(tokens: list[str]) -> tuple[int | None, int]:
    """Parse a spoken integer from the start of tokens. Returns (value, consumed)."""
    if not tokens:
        return None, 0
    if tokens[0].isdigit():
        return int(tokens[0]), 1

    # compound ordinals: twenty-second / twenty second
    if tokens[0] in _TENS:
        tens = _TENS[tokens[0]]
        if len(tokens) > 1:
            nxt = tokens[1].replace("-", "")
            if nxt in _ONES:
                return tens + _ONES[nxt], 2
            if nxt in _ORDINAL_WORDS and _ORDINAL_WORDS[nxt] < 10:
                return tens + _ORDINAL_WORDS[nxt], 2
        if tokens[0] + "ieth" in _ORDINAL_WORDS or tokens[0] in ("twenty", "thirty"):
            # "twentieth" as single token handled below
            pass
        return tens, 1

    if tokens[0] in _ORDINAL_WORDS:
        return _ORDINAL_WORDS[tokens[0]], 1
    if tokens[0] in _ONES:
        return _ONES[tokens[0]], 1

    # hyphenated twenty-second as one token
    if "-" in tokens[0]:
        parts = tokens[0].split("-")
        val, used = _parse_spoken_number(parts)
        if val is not None and used == len(parts):
            return val, 1
    return None, 0


def _parse_spoken_year(tokens: list[str]) -> tuple[int | None, int]:
    if not tokens:
        return None, 0
    if tokens[0].isdigit() and len(tokens[0]) == 4:
        return int(tokens[0]), 1
    if tokens[0].isdigit() and len(tokens[0]) == 2:
        return None, 0  # reject two-digit years

    # two thousand five / two thousand and five
    if (
        len(tokens) >= 3
        and tokens[0] == "two"
        and tokens[1] == "thousand"
    ):
        rest = tokens[2:]
        if rest and rest[0] == "and":
            rest = rest[1:]
        if not rest:
            return 2000, 2 + (1 if len(tokens) > 2 and tokens[2] == "and" else 0)
        ones, used = _parse_spoken_number(rest)
        if ones is None:
            return None, 0
        if ones > 999:
            return None, 0
        consumed = 2 + (1 if len(tokens) > 2 and tokens[2] == "and" else 0) + used
        return 2000 + ones, consumed

    # nineteen ninety five
    if tokens[0] in ("nineteen", "eighteen", "seventeen"):
        century = {"nineteen": 1900, "eighteen": 1800, "seventeen": 1700}[tokens[0]]
        if len(tokens) == 1:
            return None, 0
        rest_val, used = _parse_spoken_number(tokens[1:])
        if rest_val is None or rest_val > 99:
            return None, 0
        return century + rest_val, 1 + used

    # twenty twenty five → 2025; twenty nineteen → 2019; twenty oh five → 2005
    if tokens[0] == "twenty":
        rest = tokens[1:]
        if not rest:
            return None, 0
        if rest[0] in ("oh", "o", "zero", "aught", "nought"):
            if len(rest) == 1:
                return 2000, 2
            ones, used = _parse_spoken_number(rest[1:])
            if ones is None or ones > 9:
                return None, 0
            return 2000 + ones, 2 + used
        # Require a tens/teen word so bare "twenty five" stays unambiguous.
        if rest[0] in _TENS or (rest[0] in _ONES and _ONES[rest[0]] >= 10):
            rest_val, used = _parse_spoken_number(rest)
            if rest_val is not None and 10 <= rest_val <= 99:
                return 2000 + rest_val, 1 + used
        return None, 0

    return None, 0


def _month_name_value(token: str) -> int | None:
    return _MONTHS.get(token.lower().strip("."))


def _make_date(year: int, month: int, day: int) -> DateParseResult:
    today = date.today()
    try:
        dt = date(year, month, day)
    except ValueError:
        return DateParseResult(status="invalid", reason="impossible_calendar_date")
    if dt > today:
        return DateParseResult(status="invalid", reason="future_date")
    if year < 1900:
        return DateParseResult(status="invalid", reason="year_too_early")
    normalized = f"{month:02d}-{day:02d}-{year:04d}"
    spoken = dt.strftime("%B %-d, %Y") if False else dt.strftime("%B ") + f"{dt.day}, {dt.year}"
    return DateParseResult(
        status="valid",
        normalized=normalized,
        spoken=spoken,
    )


def _from_ymd(year: int, month: int, day: int) -> DateParseResult:
    return _make_date(year, month, day)


def _parse_numeric_parts(a: int, b: int, year: int) -> DateParseResult:
    """Interpret two numeric components before a 4-digit year.

    Supports both MM-DD-YYYY and DD-MM-YYYY. When the first number is > 12,
    treat as day-month (e.g. 22-10-2003 → October 22, 2003).
    """
    if year < 1000 or year > 2100:
        return DateParseResult(status="invalid", reason="invalid_year")

    # ISO already handled elsewhere; here a/b are month/day candidates.
    a_ok_month = 1 <= a <= 12
    b_ok_month = 1 <= b <= 12
    a_ok_day = 1 <= a <= 31
    b_ok_day = 1 <= b <= 31

    if a > 12 and b_ok_month and a_ok_day:
        # day-month-year (DD-MM-YYYY)
        return _from_ymd(year, b, a)
    if b > 12 and a_ok_month and b_ok_day:
        # month-day-year (MM-DD-YYYY)
        return _from_ymd(year, a, b)
    if a_ok_month and b_ok_day and b_ok_month and a_ok_day and a != b:
        # both could be month → ambiguous
        alt1 = _from_ymd(year, a, b)
        alt2 = _from_ymd(year, b, a)
        alts = []
        if alt1.status == "valid" and alt1.normalized:
            alts.append(alt1.normalized)
        if alt2.status == "valid" and alt2.normalized and alt2.normalized not in alts:
            alts.append(alt2.normalized)
        if len(alts) >= 2:
            return DateParseResult(
                status="ambiguous",
                reason="ambiguous_numeric_date",
                alternatives=alts,
                spoken=(
                    f"I heard a date that could be {alts[0]} or {alts[1]}. "
                    "Which one is correct?"
                ),
            )
        if len(alts) == 1:
            # Only one calendar-valid interpretation
            return _from_ymd(
                year,
                int(alts[0][0:2]),
                int(alts[0][3:5]),
            )
        return DateParseResult(status="invalid", reason="impossible_calendar_date")
    if a_ok_month and b_ok_day:
        return _from_ymd(year, a, b)
    if b_ok_month and a_ok_day:
        return _from_ymd(year, b, a)
    return DateParseResult(status="invalid", reason="invalid_month_or_day")


def _parse_iso(text: str) -> DateParseResult | None:
    m = re.fullmatch(r"(\d{4})\s*-\s*(\d{1,2})\s*-\s*(\d{1,2})", text.replace(" ", ""))
    if not m:
        # also allow spaces already normalized away
        m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", text.replace(" ", ""))
    if not m:
        return None
    year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
    return _from_ymd(year, month, day)


def _parse_numeric_date(text: str) -> DateParseResult | None:
    compact = text.replace(" ", "")
    # Reject two-digit years explicitly: mm-dd-yy
    if re.fullmatch(r"\d{1,2}-\d{1,2}-\d{2}", compact):
        return DateParseResult(status="invalid", reason="require_four_digit_year")

    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", compact)
    if m:
        return _from_ymd(int(m.group(1)), int(m.group(2)), int(m.group(3)))

    m = re.fullmatch(r"(\d{1,2})-(\d{1,2})-(\d{4})", compact)
    if m:
        return _parse_numeric_parts(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    return None


def _parse_year_tokens(after: list[str]) -> DateParseResult | tuple[int, int]:
    if not after:
        return DateParseResult(status="invalid", reason="missing_year")
    year, _y = _parse_spoken_year(after)
    if year is None and after[0].isdigit() and len(after[0]) == 4:
        year = int(after[0])
    if year is None:
        if after[0].isdigit() and len(after[0]) == 2:
            return DateParseResult(status="invalid", reason="require_four_digit_year")
        return DateParseResult(status="invalid", reason="missing_year")
    return year, 0


def _parse_month_name_date(text: str) -> DateParseResult | None:
    tokens = [t for t in text.replace("-", " ").split() if t]
    if not tokens:
        return None

    # Prefer Day Month Year when the first token is a day (e.g. "22 August 2005").
    day, used = _parse_spoken_number(tokens)
    if day is not None and 1 <= day <= 31 and used < len(tokens):
        month = _month_name_value(tokens[used])
        if month is not None:
            year_or_err = _parse_year_tokens(tokens[used + 1 :])
            if isinstance(year_or_err, DateParseResult):
                return year_or_err
            year, _ = year_or_err
            return _from_ymd(year, month, day)

    # Pattern: Month Day Year
    for i, tok in enumerate(tokens):
        month = _month_name_value(tok)
        if month is None:
            continue
        rest = tokens[i + 1 :]
        if not rest:
            return DateParseResult(status="invalid", reason="missing_day_or_year")
        day, used = _parse_spoken_number(rest)
        if day is None or not (1 <= day <= 31):
            continue
        year_or_err = _parse_year_tokens(rest[used:])
        if isinstance(year_or_err, DateParseResult):
            return year_or_err
        year, _ = year_or_err
        return _from_ymd(year, month, day)

    return None


def normalize_dob(raw: str) -> DateParseResult:
    """Normalize a caller DOB expression to MM-DD-YYYY when unambiguous."""
    text = _preprocess(raw)
    if not text:
        return DateParseResult(status="invalid", reason="empty")

    # Incomplete: month + day only, no year tokens / spoken-year cues.
    year_cues = (
        "thousand",
        "seventeen",
        "eighteen",
        "nineteen",
        "twenty",  # twenty twenty five / twenty oh five
    )
    if not re.search(r"\b\d{4}\b", text) and not any(c in text for c in year_cues):
        # month name present but no year
        if any(_month_name_value(t) for t in text.replace("-", " ").split()):
            return DateParseResult(status="invalid", reason="missing_year")

    iso = _parse_iso(text.replace(" ", ""))
    if iso is not None:
        return iso

    numeric = _parse_numeric_date(text)
    if numeric is not None:
        return numeric

    named = _parse_month_name_date(text)
    if named is not None:
        return named

    # Spoken-only without separators already handled in month-name path.
    return DateParseResult(status="invalid", reason="unrecognized_date_format")


def is_canonical_mm_dd_yyyy(value: str) -> bool:
    text = (value or "").strip()
    if not re.fullmatch(r"\d{2}-\d{2}-\d{4}", text):
        return False
    month, day, year = int(text[0:2]), int(text[3:5]), int(text[6:10])
    try:
        date(year, month, day)
    except ValueError:
        return False
    return True


def spoken_from_canonical(normalized: str) -> str:
    """Format canonical MM-DD-YYYY for short TTS read-back (e.g. July 5, 2003)."""
    text = (normalized or "").strip().replace("/", "-")
    if not is_canonical_mm_dd_yyyy(text):
        return ""
    month, day, year = int(text[0:2]), int(text[3:5]), int(text[6:10])
    try:
        dt = date(year, month, day)
    except ValueError:
        return ""
    return f"{dt.strftime('%B')} {dt.day}, {dt.year}"


def clarification_spoken(result: DateParseResult) -> str:
    if result.status == "ambiguous":
        alts = result.alternatives or []
        if len(alts) >= 2:
            a = datetime.strptime(alts[0], "%m-%d-%Y").strftime("%B ") + str(
                int(alts[0][3:5])
            ) + f", {alts[0][6:10]}"
            b = datetime.strptime(alts[1], "%m-%d-%Y").strftime("%B ") + str(
                int(alts[1][3:5])
            ) + f", {alts[1][6:10]}"
            return (
                f"That date could be {a}, or {b}. "
                "Which one is correct? Please say the month and day clearly."
            )
        return result.spoken or "That date is ambiguous. Please say the month and day clearly."
    reason = result.reason or "invalid"
    if reason == "missing_year" or reason == "require_four_digit_year":
        return (
            "I need the full four-digit year for the date of birth. "
            "Please say the month, day, and full year."
        )
    if reason == "future_date":
        return "That date of birth is in the future. Please say the correct date with the full year."
    if reason == "impossible_calendar_date":
        return "That does not look like a real calendar date. Please say the date of birth again."
    return (
        "I could not understand that date of birth. "
        "Please say it again, for example August 22, 2005."
    )
