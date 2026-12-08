"""Sanitize tool values before Playwright fill.

Retell occasionally appends tool/prompt junk to an otherwise valid value
(e.g. ``Jackson'}}]…`` or ``84321']}] assistant to=functions…``).
Never log the raw value — it may contain PHI.
"""

from __future__ import annotations

import re

# Cut at first injection / markup / prompt-leak marker.
# Apostrophes are allowed in person names (O'Brien), so keep them out of this set.
_JUNK_CUT = re.compile(
    r"[\]\}\[\{【】<>|*_@#$%^&=\\/;\"`]"
    r"|\bsystem\b"
    r"|\brecover\b"
    r"|\bmalform"
    r"|\bassistant\b"
    r"|\bfunctions?\b"
    r"|\bsubmit_field\b"
    r"|\bjson\b",
    re.IGNORECASE,
)

# MRN values should never include quotes from leaked tool JSON.
_MRN_JUNK_CUT = re.compile(
    r"[\]\}\[\{【】<>|*_@#$%^&=\\/;\"'`]"
    r"|\bsystem\b"
    r"|\brecover\b"
    r"|\bmalform"
    r"|\bassistant\b"
    r"|\bfunctions?\b"
    r"|\bsubmit_field\b"
    r"|\bjson\b",
    re.IGNORECASE,
)

_NAME_FIELDS = frozenset({"first_name", "middle_name", "last_name"})
_FREE_TEXT_FIELDS = frozenset(
    {
        "email",
        "street_address",
        "apt_suite",
        "city",
        "zip",
        "pcp",
        "medicaid_case_number",
        "medicaid_subscriber_id",
    }
)
_MRN_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9\-]{0,39}")
_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
_EMAIL_FIND_RE = re.compile(
    r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"
)
_ZIP_RE = re.compile(r"^\d{5}(?:-\d{4})?$")


def normalize_spoken_email(value: str) -> str | None:
    """Turn spoken/typed email into a canonical address, or None if unusable.

    Accepts ``pat@example.com`` and speech like ``pat at gmail dot com``.
    """
    original = (value or "").strip()
    if not original:
        return None
    text = original.split("\n", 1)[0].strip()
    # Prefer an already-formed address (ignore trailing ASR/tool junk).
    found = _EMAIL_FIND_RE.search(text)
    if found:
        token = found.group(0).lower()
        return token if _EMAIL_RE.fullmatch(token) else None

    lowered = text.lower()
    lowered = re.sub(r"[^\w@.\-+%\s]", " ", lowered)
    lowered = re.sub(r"\s+", " ", lowered).strip()
    lowered = re.sub(
        r"^(?:um+|uh+|er+|okay|ok|so|well|and|my|the|their|his|her|"
        r"email(?:\s+address)?(?:\s+is)?|it(?:'s| is)|is)\s+",
        "",
        lowered,
    )
    # Word operators → symbols (order matters: multi-word first).
    lowered = re.sub(r"\bunder\s*score\b", "_", lowered)
    lowered = re.sub(r"\bunderscore\b", "_", lowered)
    lowered = re.sub(r"\bhyphen\b|\bdash\b", "-", lowered)
    lowered = re.sub(r"\bplus\b", "+", lowered)
    lowered = re.sub(r"\b(?:dot|period)\b", ".", lowered)
    # First "at" separates local / domain.
    if " at " in lowered:
        local, _, domain = lowered.partition(" at ")
        lowered = f"{local.strip()}@{domain.strip()}"
    elif re.search(r"\bat\b", lowered) and "@" not in lowered:
        lowered = re.sub(r"\bat\b", "@", lowered, count=1)
    # Drop remaining spaces.
    candidate = re.sub(r"\s+", "", lowered)
    candidate = candidate.strip(".-_")
    if not _EMAIL_RE.fullmatch(candidate):
        return None
    return candidate.lower()

# "my first name is Murali" / "it's Murali" / "name is John"
_NAME_IS_RE = re.compile(
    r"(?i)\b(?:(?:first|middle|last|sur)\s+)?names?\s+is\s+"
    r"(?P<name>[A-Za-z][A-Za-z'.\-]*(?:\s+[A-Za-z][A-Za-z'.\-]*){0,2})"
)
_ITS_NAME_RE = re.compile(
    r"(?i)\b(?:it'?s|that'?s|this is)\s+"
    r"(?P<name>[A-Za-z][A-Za-z'.\-]*)"
)
# Spoken multi-letter name then letter spelling: "Murali - m u r a l i"
# Spoken must be 2+ letters so "H. A R R Y" is NOT treated as name=H + spelling=ARRY.
_SPELLING_TAIL_RE = re.compile(
    r"(?i)^(?P<spoken>[A-Za-z][A-Za-z'.\-]{1,})\s*[.\-,:]?\s+"
    r"(?P<letters>(?:[A-Za-z]\s*[.\-,:]?\s+){2,}[A-Za-z])\s*[.\-,:]?\s*$"
)
# Pure letter-by-letter spelling; allow ASR punctuation: "H. A R R Y" / "H, A, R, R, Y"
_LETTER_ONLY_RE = re.compile(
    r"(?i)^(?:[A-Za-z]\s*[.\-,:]?\s+){2,}[A-Za-z]\s*[.\-,:]?\s*$"
)
_FILLER_LEAD_RE = re.compile(
    r"(?i)^(?:um+|uh+|so|well|okay|ok|please|the\s+name\s+is|"
    r"(?:my|their|his|her|the)\s+(?:first|middle|last)\s+name\s+is)\s+"
)


def _collapse_spelled_letters(text: str) -> str | None:
    """Join single-letter tokens from a spelling utterance (keep the first letter)."""
    tokens = re.findall(r"[A-Za-z]+", text or "")
    if len(tokens) < 3:
        return None
    # Prefer runs of single letters (ignore short filler words).
    letters = [t for t in tokens if len(t) == 1]
    if len(letters) >= 3 and len(letters) >= len(tokens) - 1:
        return "".join(letters)
    return None


def is_person_name_field(field_id: str) -> bool:
    return (field_id or "").strip().lower() in _NAME_FIELDS


def is_free_text_field(field_id: str) -> bool:
    return (field_id or "").strip().lower() in _FREE_TEXT_FIELDS


def _title_person_name(name: str) -> str:
    parts: list[str] = []
    for part in re.split(r"([\s\-]+)", name.strip()):
        if not part or part.isspace() or part == "-":
            parts.append(part)
            continue
        if "'" in part:
            segs = [
                (s[:1].upper() + s[1:].lower()) if s else s for s in part.split("'")
            ]
            parts.append("'".join(segs))
        else:
            parts.append(part[:1].upper() + part[1:].lower())
    return "".join(parts).strip(" -'")


def spoken_spelling(name: str) -> str:
    """Murali → 'M-U-R-A-L-I' for voice confirmation."""
    letters = [ch.upper() for ch in (name or "") if ch.isalpha()]
    return "-".join(letters)


def spoken_identifier_chars(value: str) -> str:
    """ABC123 → 'A-B-C-1-2-3' for voice ID confirmation."""
    chars = [ch.upper() for ch in (value or "") if ch.isalnum()]
    return "-".join(chars)


def looks_like_letter_spelling(value: str) -> bool:
    """True when the utterance is (or ends with) letter-by-letter spelling."""
    text = re.sub(r"\s+", " ", (value or "").strip())
    if not text:
        return False
    if _LETTER_ONLY_RE.match(text):
        return True
    if _SPELLING_TAIL_RE.match(text):
        return True
    return _collapse_spelled_letters(text) is not None


def extract_spoken_person_name(value: str) -> str | None:
    """Pull a clean person name from speech (phrases, spelling, filler)."""
    original = (value or "").strip()
    if not original:
        return None

    # Never treat "which one?" / "come again" / etc. as a person name.
    from app.field_sequence import is_clarification_request

    if is_clarification_request(original):
        return None

    text = original
    cut = _JUNK_CUT.search(text)
    if cut and cut.start() > 0:
        text = text[: cut.start()]
    elif cut and cut.start() == 0:
        return None
    text = re.sub(r"\s+", " ", text).strip()

    # Letter spelling alone: "m u r a l i" / "H. A R R Y" → keep EVERY letter.
    if _LETTER_ONLY_RE.match(text):
        collapsed = _collapse_spelled_letters(text) or "".join(
            ch for ch in text if ch.isalpha()
        )
        return _title_person_name(collapsed) if collapsed else None

    collapsed_only = _collapse_spelled_letters(text)
    if collapsed_only and _LETTER_ONLY_RE.match(
        re.sub(r"[^A-Za-z]+", " ", text).strip()
    ):
        return _title_person_name(collapsed_only)

    # Spoken + spelling: prefer the spelled letters (caller is correcting).
    spell = _SPELLING_TAIL_RE.match(text)
    if spell:
        letters = spell.group("letters") or ""
        collapsed = _collapse_spelled_letters(letters) or "".join(
            ch for ch in letters if ch.isalpha()
        )
        if len(collapsed) >= 2:
            return _title_person_name(collapsed)

    # "my first name is murali" / "name is murali"
    for pattern in (_NAME_IS_RE, _ITS_NAME_RE):
        m = pattern.search(text)
        if m:
            candidate = (m.group("name") or "").strip(" -'.")
            if candidate and not looks_like_letter_spelling(candidate):
                return _title_person_name(candidate)

    text = _FILLER_LEAD_RE.sub("", text).strip(" -'.")

    # Keep only name-safe characters; stop at first junk symbol.
    cleaned_chars: list[str] = []
    for ch in text:
        if ch.isalpha() or ch in " -'.":
            cleaned_chars.append(ch)
        elif ch in "\t\r\n":
            cleaned_chars.append(" ")
        else:
            break
    cleaned = re.sub(r"\s+", " ", "".join(cleaned_chars)).strip(" -'.")
    if not cleaned or not cleaned[0].isalpha():
        return None

    tokens = cleaned.split()
    # Pure single-letter spelling after cleanup: keep the FIRST letter too.
    if tokens and all(len(t) == 1 for t in tokens) and len(tokens) >= 3:
        return _title_person_name("".join(tokens))
    # "Murali m u r a l i" — drop the spoken word, keep the spelling letters.
    if len(tokens) >= 4 and len(tokens[0]) > 1 and all(len(t) == 1 for t in tokens[1:]):
        return _title_person_name("".join(tokens[1:]))
    if len(tokens) >= 2 and all(len(t) == 1 for t in tokens[1:]):
        cleaned = tokens[0]
    elif len(tokens) > 3:
        # Too many words for a name — keep first token after lead-in strip.
        cleaned = tokens[0]

    if len(cleaned) > 80:
        cleaned = cleaned[:80].rstrip(" -'.")
    return _title_person_name(cleaned)


def sanitize_person_name(value: str) -> tuple[str | None, bool]:
    """Return ``(cleaned_or_none, was_modified)``.

    ``None`` means the value is not a usable person name.
    Extracts the name from phrases and letter spellings.
    """
    original = (value or "").strip()
    if not original:
        return None, False

    cleaned = extract_spoken_person_name(original)
    if not cleaned:
        return None, True
    modified = cleaned.casefold() != original.casefold()
    return cleaned, modified


_MEDICAID_FILLER = frozenset(
    {
        "the",
        "a",
        "an",
        "my",
        "their",
        "his",
        "her",
        "its",
        "it",
        "is",
        "id",
        "ids",
        "number",
        "num",
        "medicaid",
        "subscriber",
        "member",
        "please",
        "for",
        "and",
        "its",
        "it's",
        "thats",
        "that's",
        "yes",
        "yeah",
        "yep",
        "no",
        "nope",
        "skip",
        "none",
    }
)


# Spoken letter names (ASR spelling) → single letters.
_LETTER_NAMES: dict[str, str] = {
    "ay": "A",
    "eh": "A",
    "bee": "B",
    "be": "B",
    "see": "C",
    "sea": "C",
    "dee": "D",
    "ee": "E",
    "eff": "F",
    "gee": "G",
    "aitch": "H",
    "aitchh": "H",
    "eye": "I",
    "jay": "J",
    "kay": "K",
    "el": "L",
    "ell": "L",
    "em": "M",
    "en": "N",
    "oh": "O",  # ambiguous with zero — prefer digit context below
    "pee": "P",
    "cue": "Q",
    "queue": "Q",
    "are": "R",
    "ar": "R",
    "ess": "S",
    "tee": "T",
    "you": "U",
    "ve": "V",
    "vee": "V",
    "doubleu": "W",
    "double": "W",  # "double u"
    "ex": "X",
    "why": "Y",
    "zee": "Z",
    "zed": "Z",
}


def extract_medicaid_subscriber_id(value: str) -> str | None:
    """Pull an alphanumeric Medicaid Subscriber ID — keep letters AND digits.

    Handles continuous IDs (``AB12-345``), spaced spelling (``A B 1 2 3``),
    and mixed speech (``A B C one two three`` → ``ABC123``).
    Never digit-only when letters were spoken.
    Never treat Household Role answers (``non dependent``, ``spouse``, …) as IDs.
    """
    from app.catalog_match import match_catalog_option
    from app.form_options import HOUSEHOLD_ROLES
    from app.spoken_digits import _DIGIT_WORDS, _MULTI, spoken_id_to_digits

    original = (value or "").strip()
    if not original:
        return None

    # Defense: household roles must never be typed into Medicaid Subscriber ID.
    if match_catalog_option(original, HOUSEHOLD_ROLES):
        return None

    text = original
    cut = _MRN_JUNK_CUT.search(text)
    if cut and cut.start() > 0:
        text = text[: cut.start()]
    elif cut and cut.start() == 0:
        return None
    text = re.sub(r"\s+", " ", text).strip()
    lowered = text.lower().strip(" .")

    # Never treat gate/skip speech as an ID.
    if lowered in _MEDICAID_FILLER or lowered in {
        "yes",
        "y",
        "yeah",
        "yep",
        "no",
        "n",
        "skip",
        "none",
        "__skip__",
    }:
        return None

    # Strip common lead-ins then re-parse.
    text = re.sub(
        r"(?i)^(the\s+)?(medicaid\s+)?(subscriber\s+)?(id|number)?\s*(is|:)?\s*",
        "",
        text,
    ).strip()
    text = re.sub(r"(?i)^(it'?s|that'?s)\s+", "", text).strip()

    # "B as in Bravo" / "A for apple" → keep the letter, drop the word.
    text = re.sub(
        r"(?i)\b([A-Za-z])\s+(?:as\s+in|for|like)\s+[A-Za-z][A-Za-z']*",
        r"\1",
        text,
    )

    # Walk tokens: keep letters, convert digit words, keep alnum chunks.
    raw_tokens = re.findall(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*", text)
    out: list[str] = []
    i = 0
    while i < len(raw_tokens):
        tok = raw_tokens[i]
        low = tok.lower()
        if low in _MEDICAID_FILLER and len(low) > 1:
            i += 1
            continue
        # "double u" → W
        if low == "double" and i + 1 < len(raw_tokens) and raw_tokens[i + 1].lower() in {
            "u",
            "you",
        }:
            out.append("W")
            i += 2
            continue
        if low in _DIGIT_WORDS:
            out.append(_DIGIT_WORDS[low])
            i += 1
            continue
        if low in _MULTI:
            out.append(_MULTI[low])
            i += 1
            continue
        if low in _LETTER_NAMES and low != "oh":
            out.append(_LETTER_NAMES[low])
            i += 1
            continue
        if len(tok) == 1 and tok.isalpha():
            out.append(tok.upper())
            i += 1
            continue
        if tok.isdigit() or re.search(r"\d", tok):
            out.append(tok)
            i += 1
            continue
        if tok.isalpha() and len(tok) >= 2 and low not in _MEDICAID_FILLER:
            # Continuous letter block of the ID (e.g. ABC in ABC123 split wrong)
            out.append(tok.upper() if len(tok) <= 6 else tok)
            i += 1
            continue
        i += 1

    collapsed = "".join(out).strip("-")
    collapsed = re.sub(r"-+", "-", collapsed)
    if len(collapsed) >= 2:
        return collapsed[:40]

    # Fallback: continuous alnum token with a digit.
    tokens = re.findall(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*", text)
    useful = [t for t in tokens if not (t.lower() in _MEDICAID_FILLER and len(t) > 1)]
    with_digit = [t for t in useful if re.search(r"\d", t)]
    if with_digit:
        return max(with_digit, key=len)[:40]

    digits = spoken_id_to_digits(text)
    if digits:
        return digits[:40].rstrip("-")

    if not useful:
        return None
    joined = "".join(useful).strip("-")
    if len(joined) < 2 or joined.lower() in _MEDICAID_FILLER:
        return None
    return joined[:40]


def sanitize_medicaid_subscriber_id(value: str) -> tuple[str | None, bool]:
    """Sanitize Medicaid Subscriber ID (letters + digits)."""
    original = (value or "").strip()
    if not original:
        return None, False
    cleaned = extract_medicaid_subscriber_id(original)
    if not cleaned:
        return None, True
    return cleaned, cleaned != original


def sanitize_mrn(value: str) -> tuple[str | None, bool]:
    """Return ``(cleaned_mrn_or_none, was_modified)``.

    Converts spoken digit words (``Five`` → ``5``, ``eight four three`` → ``843``),
    keeps a leading alphanumeric/hyphen MRN token, and drops tool-call junk.
    ``None`` means no usable MRN remains.
    """
    from app.spoken_digits import spoken_id_to_digits

    original = (value or "").strip()
    if not original:
        return None, False

    # Spoken number words with no digits → convert first (e.g. "Five").
    if not re.search(r"\d", original):
        spoken_digits = spoken_id_to_digits(original)
        if spoken_digits:
            cleaned = spoken_digits[:40].rstrip("-")
            return cleaned, cleaned != original

    text = original
    cut = _MRN_JUNK_CUT.search(text)
    if cut and cut.start() > 0:
        text = text[: cut.start()]
    elif cut and cut.start() == 0:
        spoken_digits = spoken_id_to_digits(original)
        if spoken_digits:
            return spoken_digits[:40].rstrip("-"), True
        return None, True

    # Mixed speech+digits only when digit *words* are present (not labels like MRN-).
    if re.search(
        r"\b(zero|oh|one|two|three|four|five|six|seven|eight|nine|ten)\b",
        text,
        re.I,
    ):
        spoken_digits = spoken_id_to_digits(text)
        if spoken_digits:
            cleaned = spoken_digits[:40].rstrip("-")
            if cleaned:
                return cleaned, cleaned != original

    cleaned_chars: list[str] = []
    for ch in text:
        if ch.isalnum() or ch == "-":
            cleaned_chars.append(ch)
        else:
            break
    cleaned = "".join(cleaned_chars).strip("-")
    if not cleaned:
        match = _MRN_TOKEN.search(original)
        if not match:
            return None, True
        cleaned = match.group(0)
    if len(cleaned) > 40:
        cleaned = cleaned[:40].rstrip("-")
    if not cleaned:
        return None, True
    return cleaned, cleaned != original


# Free-text junk: brackets / tool words. Keep @ (email) and ' (O'Fallon).
_FREE_TEXT_JUNK = re.compile(
    r"[\]\}\[\{【】<>|*_#$%^&=\\/;\"`]"
    r"|\bsystem\b"
    r"|\brecover\b"
    r"|\bmalform"
    r"|\bassistant\b"
    r"|\bfunctions?\b"
    r"|\bsubmit_field\b"
    r"|\bjson\b",
    re.IGNORECASE,
)


def _cut_free_text_junk(text: str) -> str | None:
    """Cut at first tool/prompt junk marker. None if junk starts the value."""
    cut = _FREE_TEXT_JUNK.search(text)
    if cut and cut.start() > 0:
        return text[: cut.start()].strip()
    if cut and cut.start() == 0:
        return None
    return text


def sanitize_free_text(field_id: str, value: str) -> tuple[str | None, bool]:
    """Sanitize non-name free-text fields before Playwright fill.

    Rejects tool-syntax leakage. Applies light field-specific shape checks.
    ``None`` means the value is not usable.
    """
    fid = (field_id or "").strip().lower()
    original = (value or "").strip()
    if not original:
        return None, False
    if fid not in _FREE_TEXT_FIELDS:
        return original, False

    # Drop obvious ASR/tool bleed after the first line.
    text = original.split("\n", 1)[0].strip()

    if fid == "email":
        token = normalize_spoken_email(text)
        if not token:
            return None, True
        # Reject if tool markers appear before a typed @ email.
        at_pos = text.find("@")
        if at_pos > 0 and _FREE_TEXT_JUNK.search(text[:at_pos]):
            return None, True
        return token, token != original

    cut = _cut_free_text_junk(text)
    if cut is None:
        return None, True
    text = cut

    if fid == "zip":
        digits = re.sub(r"[^\d\-]", "", text.split()[0] if text.split() else text)
        if not _ZIP_RE.fullmatch(digits):
            return None, True
        return digits, digits != original

    if fid == "city":
        cleaned_chars: list[str] = []
        for ch in text:
            if ch.isalpha() or ch in " -.'":
                cleaned_chars.append(ch)
            elif ch in "\t\r\n":
                cleaned_chars.append(" ")
            else:
                break
        cleaned = re.sub(r"\s+", " ", "".join(cleaned_chars)).strip(" -.'")
        if not cleaned or not cleaned[0].isalpha():
            return None, True
        if len(cleaned) > 80:
            cleaned = cleaned[:80].rstrip(" -.'")
        return cleaned, cleaned != original

    if fid in ("street_address", "apt_suite"):
        allowed = set(" -.#,/'")
        cleaned_chars: list[str] = []
        for ch in text:
            if ch.isalnum() or ch in allowed:
                cleaned_chars.append(ch)
            elif ch in "\t\r\n":
                cleaned_chars.append(" ")
            else:
                break
        cleaned = re.sub(r"\s+", " ", "".join(cleaned_chars)).strip(" -.#,/'")
        if not cleaned:
            return None, True
        if len(cleaned) > 120:
            cleaned = cleaned[:120].rstrip(" -.#,/'")
        return cleaned, cleaned != original

    if fid == "medicaid_subscriber_id":
        return sanitize_medicaid_subscriber_id(original)

    if fid in ("pcp", "medicaid_case_number"):
        allowed = set(" -.'/#")
        cleaned_chars: list[str] = []
        for ch in text:
            if ch.isalnum() or ch in allowed:
                cleaned_chars.append(ch)
            elif ch in "\t\r\n":
                cleaned_chars.append(" ")
            else:
                break
        cleaned = re.sub(r"\s+", " ", "".join(cleaned_chars)).strip(" -.'/#")
        if not cleaned:
            return None, True
        if len(cleaned) > 100:
            cleaned = cleaned[:100].rstrip(" -.'/#")
        return cleaned, cleaned != original

    return text, text != original
