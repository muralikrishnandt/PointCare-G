"""Match spoken / typed values to dropdown catalog options."""

from __future__ import annotations

import re


def norm_key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def _strip_filler(text: str) -> str:
    """Drop common spoken lead-ins so 'they are a child' → 'a child'."""
    t = norm_key(text)
    if not t:
        return ""
    t = re.sub(r"\bhouse hold\b", "household", t)
    # Repeated soft lead-ins from ASR / conversational answers.
    # Apostrophes are already stripped by norm_key ("it's" → "it s").
    lead = (
        r"^(?:um+|uh+|er+|ah+|like|so|well|okay|ok|and|its|it s|it is|"
        r"they(?: re| are)?|he(?: s| is)?|she(?: s| is)?|we(?: re| are)?|"
        r"the member(?: s| is)?|member is|sex is|gender is|their|his|her|"
        r"a|an|the|i think(?: it(?: s| is)?)?|probably|maybe)\s+"
    )
    for _ in range(4):
        nxt = re.sub(lead, "", t)
        if nxt == t:
            break
        t = nxt
    return t.strip()


# Longest-first household / sex spoken aliases → exact catalog label.
_ALIASES: tuple[tuple[str, str], ...] = (
    # Household — multi-word first
    ("head of the household", "Head of Household"),
    ("head of household", "Head of Household"),
    ("head of house", "Head of Household"),
    ("household head", "Head of Household"),
    ("head household", "Head of Household"),
    ("domestic partner", "Domestic Partner"),
    ("other dependent", "Other Dependent"),
    ("non dependent", "Non-Dependent"),
    ("nondependent", "Non-Dependent"),
    ("not dependent", "Non-Dependent"),
    # Household — short
    ("children", "Child"),
    ("child", "Child"),
    ("kids", "Child"),
    ("kid", "Child"),
    ("son", "Child"),
    ("daughter", "Child"),
    ("spouse", "Spouse"),
    ("wife", "Spouse"),
    ("husband", "Spouse"),
    ("partner", "Domestic Partner"),
    ("hoh", "Head of Household"),
    ("head", "Head of Household"),
    # Preferred Contact Method (longest first)
    ("mail delivery", "Mail Delivery"),
    ("not available", "Not Available"),
    ("cellular phone", "Cell Phone"),
    ("cell phone", "Cell Phone"),
    ("sell phone", "Cell Phone"),  # common ASR miss for "cell phone"
    ("self phone", "Cell Phone"),  # common ASR miss for "cell phone"
    ("cel phone", "Cell Phone"),
    ("home phone", "Home Phone"),
    ("mobile phone", "Cell Phone"),
    ("cellphone", "Cell Phone"),
    ("cellfone", "Cell Phone"),
    ("cellular", "Cell Phone"),
    ("homephone", "Home Phone"),
    ("text message", "SMS"),
    ("texting", "SMS"),
    ("email", "Email"),
    ("e mail", "Email"),
    ("sms", "SMS"),
    ("text", "SMS"),
    ("cell", "Cell Phone"),
    ("mobile", "Cell Phone"),
    ("home", "Home Phone"),
    ("mail", "Mail Delivery"),
    ("postal", "Mail Delivery"),
    ("unavailable", "Not Available"),
    ("none", "Not Available"),
    # Sex — include common ASR misses (longest / clearest first)
    ("fee male", "Female"),
    ("fee mail", "Female"),
    ("she female", "Female"),
    ("females", "Female"),
    ("female", "Female"),
    ("femail", "Female"),
    ("femal", "Female"),
    ("woman", "Female"),
    ("women", "Female"),
    ("girl", "Female"),
    ("lady", "Female"),
    ("male", "Male"),
    ("mail", "Male"),
    ("mael", "Male"),
    ("man", "Male"),
    ("men", "Male"),
    ("boy", "Male"),
    ("guy", "Male"),
    ("other", "Other"),
    ("f", "Female"),
    ("m", "Male"),
)

# Extra flexible patterns when aliases miss (ASR inserts "the", etc.).
_PATTERN_ALIASES: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"\bhead(?:\s+of)?(?:\s+the)?\s+(?:household|house)\b"
        ),
        "Head of Household",
    ),
    (re.compile(r"\b(?:household|house)\s+head\b"), "Head of Household"),
    (re.compile(r"\bhoh\b"), "Head of Household"),
    (
        re.compile(r"\b(?:child|children|kid|kids|son|daughter)\b"),
        "Child",
    ),
    (
        re.compile(r"\b(?:spouse|wife|husband)\b"),
        "Spouse",
    ),
    (
        re.compile(r"\bdomestic\s+partner\b|\bpartner\b"),
        "Domestic Partner",
    ),
    (
        re.compile(r"\bnon[\s\-]?dependent\b|\bnot\s+dependent\b"),
        "Non-Dependent",
    ),
    (
        re.compile(r"\bother\s+dependent\b"),
        "Other Dependent",
    ),
    # Preferred Contact Method
    (re.compile(r"\be[\s\-]?mail\b"), "Email"),
    (re.compile(r"\b(?:sms|text(?:ing| message)?)\b"), "SMS"),
    (
        re.compile(
            r"\b(?:cell|sell|self|cel|cellular|mobile)(?:\s*phone)?\b|\bcell(?:phone|fone)\b"
        ),
        "Cell Phone",
    ),
    (re.compile(r"\bhome(?:\s*phone)?\b"), "Home Phone"),
    (re.compile(r"\b(?:mail(?:\s+delivery)?|postal(?:\s+mail)?)\b"), "Mail Delivery"),
    (
        re.compile(r"\b(?:not\s+available|unavailable|n/?a)\b"),
        "Not Available",
    ),
    # Sex — keep Female before Male so "female" / "fee male" never → Male
    (
        re.compile(
            r"\b(?:females?|femail|femal|fee\s*(?:male|mail|mael)|woman|women|girl|lady)\b"
        ),
        "Female",
    ),
    (re.compile(r"\b(?:male|mail|mael|man|men|boy|guy)\b"), "Male"),
    (re.compile(r"\bother\b"), "Other"),
)


def _alias_match(text: str, catalog: set[str]) -> str | None:
    """Match aliases longest-first with whole-phrase word boundaries."""
    for key, val in _ALIASES:
        if val not in catalog:
            continue
        if text == key or re.search(rf"\b{re.escape(key)}\b", text):
            return val
    for pattern, val in _PATTERN_ALIASES:
        if val not in catalog:
            continue
        if pattern.search(text):
            return val
    return None


def match_catalog_option(
    utterance: str,
    catalog: tuple[str, ...] | list[str] | None,
) -> str | None:
    """Return the exact catalog label, or None if no confident match.

    Uses exact match, then whole-word catalog phrases (so ``male`` never
    matches ``Female``), then spoken aliases / flexible household patterns.
    """
    if not catalog:
        return None
    catalog_set = set(catalog)
    raw = norm_key(utterance)
    if not raw:
        return None
    text = _strip_filler(utterance) or raw

    candidates = (text, raw) if text != raw else (text,)

    ranked = sorted(catalog, key=lambda o: len(o), reverse=True)
    for candidate in candidates:
        for opt in ranked:
            if candidate == norm_key(opt):
                return opt
        # Aliases before whole-word catalog match so ASR "fee male" → Female
        # (otherwise \bmale\b would win inside that phrase).
        hit = _alias_match(candidate, catalog_set)
        if hit:
            return hit
        for opt in ranked:
            key = norm_key(opt)
            if len(key) < 3:
                continue
            # Whole-word only — "male" must not match inside "female".
            if re.search(rf"\b{re.escape(key)}\b", candidate):
                return opt
    return None
