"""Compact, injection-safe rendering of personal data for the prompt.

Everything the model sees from the personal store goes through
`wrap_user_data()`: a `<user_data>` envelope plus neutralization of
bracketed numeric tokens, so "[2] House IPA" in a recipe name can never be
echoed as a [2] citation of a public document (plan §9.3).
"""
from __future__ import annotations

import re

# [2] / [2, 3] / [ 2 ] — citation-shaped brackets only (digits, commas).
_BRACKET_NUM_RE = re.compile(r"\[\s*(\d+(?:\s*[,;]\s*\d+)*)\s*\]")
_USER_DATA_TAG_RE = re.compile(r"<\s*(/?)\s*user_data\s*>", re.IGNORECASE)

TRUNCATION_MARK = "\n… (truncated)"


def fmt_num(value) -> str:
    """425.0 -> '425'; 3.2 -> '3.2' — compact numbers for the prompt/UI."""
    if value is None:
        return ""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if number.is_integer():
        return str(int(number))
    return f"{number:g}"


def neutralize_brackets(text: str) -> str:
    """Rewrite citation-shaped "[2]"/"[2, 3]" brackets to "(2)"/"(2, 3)"."""
    return _BRACKET_NUM_RE.sub(lambda m: f"({m.group(1)})", text or "")


def wrap_user_data(text: str) -> str:
    """Envelope data without allowing pasted delimiter/citation lookalikes."""
    safe = neutralize_brackets(text)
    safe = _USER_DATA_TAG_RE.sub(
        lambda match: f"&lt;{match.group(1)}user_data&gt;", safe
    )
    return f"<user_data>\n{safe.strip()}\n</user_data>"


def truncate(text: str, limit: int) -> str:
    """Hard-cap text with an explicit (never silent) truncation mark."""
    if limit <= 0 or len(text) <= limit:
        return text
    cut = text[: max(0, limit - len(TRUNCATION_MARK))]
    return cut.rstrip() + TRUNCATION_MARK


def humanize_age(minutes: float) -> str:
    """23.4 -> '23 min ago'; 150 -> '2 h ago'; 3000 -> '2 d ago'."""
    if minutes < 1:
        return "just now"
    if minutes < 90:
        return f"{int(round(minutes))} min ago"
    if minutes < 48 * 60:
        return f"{int(round(minutes / 60))} h ago"
    return f"{int(round(minutes / 60 / 24))} d ago"
