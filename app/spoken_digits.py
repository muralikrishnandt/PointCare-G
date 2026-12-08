"""Convert spoken number words into digit strings (for MRN / IDs / phones)."""

from __future__ import annotations

import re

# Digit-by-digit speech is the common MRN / phone pattern.
# American speech often uses "oh" for zero in phone numbers.
_DIGIT_WORDS: dict[str, str] = {
    "zero": "0",
    "oh": "0",
    "o": "0",
    "nought": "0",
    "aught": "0",
    "one": "1",
    "two": "2",
    "three": "3",
    "four": "4",
    "five": "5",
    "six": "6",
    "seven": "7",
    "eight": "8",
    "nine": "9",
}

# Occasional teens / tens said as a chunk — expand to digits.
_MULTI: dict[str, str] = {
    "ten": "10",
    "eleven": "11",
    "twelve": "12",
    "thirteen": "13",
    "fourteen": "14",
    "fifteen": "15",
    "sixteen": "16",
    "seventeen": "17",
    "eighteen": "18",
    "nineteen": "19",
    "twenty": "20",
    "thirty": "30",
    "forty": "40",
    "fifty": "50",
    "sixty": "60",
    "seventy": "70",
    "eighty": "80",
    "ninety": "90",
}

# "double four" → 44, "triple oh" → 000
_REPEAT_WORDS: dict[str, int] = {
    "double": 2,
    "triple": 3,
    "quadruple": 4,
    "quad": 4,
}


def _token_to_digit(tok: str) -> str | None:
    if tok.isdigit() and len(tok) == 1:
        return tok
    if tok in _DIGIT_WORDS:
        return _DIGIT_WORDS[tok]
    return None


def spoken_id_to_digits(value: str) -> str:
    """Turn spoken/typed ID speech into a digit (and hyphen) string.

    Examples:
      "Five" → "5"
      "eight four three two one" → "84321"
      "oh five five" → "055"
      "double four triple three" → "44333"
      "84321" → "84321"
      "MRN five" → "5"
    """
    text = (value or "").strip().lower()
    if not text:
        return ""
    text = text.replace(",", " ").replace("-", " - ")
    text = re.sub(r"[^a-z0-9\-\s]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    tokens = text.split()
    out: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "-":
            if out and out[-1] != "-":
                out.append("-")
            i += 1
            continue
        if tok in _REPEAT_WORDS and i + 1 < len(tokens):
            digit = _token_to_digit(tokens[i + 1])
            if digit is not None:
                out.append(digit * _REPEAT_WORDS[tok])
                i += 2
                continue
        if tok.isdigit():
            out.append(tok)
            i += 1
            continue
        digit = _token_to_digit(tok)
        if digit is not None:
            out.append(digit)
            i += 1
            continue
        if tok in _MULTI:
            out.append(_MULTI[tok])
            i += 1
            continue
        # Ignore filler like "mrn", "is", "number"
        i += 1
    # Collapse to digits/hyphens only.
    cleaned = "".join(out)
    cleaned = re.sub(r"-+", "-", cleaned).strip("-")
    return cleaned
