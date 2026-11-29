"""Ingredient identity matching — the hard part (PERSONAL_DATA_PLAN.md §8).

The same hop is "Citra", "Citra (US)", "Citra Pellet T90" depending on where
it appears; stock checks must not guess. Match order, SAME kind only:

1. exact normalized name,
2. learned alias (manual or previously confirmed in the draft UI),
3. token-subset ({citra} ⊆ {citra us}) — allowed only when the extra
   tokens are provenance words (US, German, …),
4. difflib ratio ≥ 0.88 AND at least one distinctive token equal,
5. otherwise `unmatched` — never silently pick the closest item.

False-positive guards: kind equality is the caller's job (items of one kind
only are passed in); a subset match where the extra token is a distinctive
modifier is REJECTED ("chocolate" never matches "chocolate rye", "munich"
never matches "munich dark"). Matching is pure — no DB, no LLM.
"""
from __future__ import annotations

import difflib
import unicodedata

# Generic words that carry no identity; dropped during normalization.
GENERIC_TOKENS = frozenset("""
    malt grain grainx hop hops pellet leaf dry liquid yeast strain extract
""".split())

# Extra tokens that only mark provenance — a subset match over them is safe
# ("citra" vs "citra us"). Anything else ("rye", "dark") is a distinctive
# modifier and blocks the match.
REGION_TOKENS = frozenset("""
    us usa uk gb de german germany cz czech au australian nz zealandian
    belgian american english englishman french slovenian slovak slovene
    polish argentian argentine australian tasmanian
""".split())

DIFFLIB_THRESHOLD = 0.88


def normalize_name(name: str) -> str:
    """NFKD, lowercase, & -> and, punctuation -> spaces, generic tokens
    dropped, whitespace collapsed. "Citra Pellet T90" -> "citra t90"."""
    text = unicodedata.normalize("NFKD", str(name or ""))
    text = text.lower().replace("&", " and ")
    text = "".join(ch if ch.isalnum() else " " for ch in text)
    tokens = [t for t in text.split() if t not in GENERIC_TOKENS]
    return " ".join(tokens)


def _token_set(normalized: str) -> frozenset:
    return frozenset(normalized.split())


def match_item(kind: str, name: str, items, aliases: dict[str, str] | None = None):
    """Best matching item for `name` among same-kind inventory `items`.

    `items` are rows/dicts with at least `name` (normalized once here).
    `aliases` maps alias_norm -> canonical_norm (learned, user-confirmed).
    Returns the matched item, or None — an unmatched line is INFORMATION,
    never a guess (plan §8).
    """
    target = normalize_name(name)
    if not target or not items:
        return None

    # 1. exact normalized name
    for item in items:
        if normalize_name(item["name"]) == target:
            return item

    # 2. learned alias -> canonical name
    if aliases:
        canonical = aliases.get(target)
        if canonical:
            for item in items:
                if normalize_name(item["name"]) == canonical:
                    return item

    target_tokens = _token_set(target)
    # 3. token subset — only over provenance extras (same tokens in another
    #    word order is a match too: "us citra" == "citra (us)")
    for item in items:
        item_tokens = _token_set(normalize_name(item["name"]))
        if not item_tokens or not target_tokens:
            continue
        extra = item_tokens - target_tokens
        missing = target_tokens - item_tokens
        if not extra and not missing:
            return item  # identical token sets, different order
        if not extra and missing:  # item name is narrower ("citra" vs "citra us")
            continue
        if extra and extra <= REGION_TOKENS:
            return item
    # 4. difflib ratio >= threshold with one distinctive token shared
    for item in items:
        item_tokens = _token_set(normalize_name(item["name"]))
        if not item_tokens:
            continue
        if not (target_tokens & item_tokens):
            continue  # no distinctive token in common
        ratio = difflib.SequenceMatcher(None, target, normalize_name(item["name"])).ratio()
        if ratio >= DIFFLIB_THRESHOLD:
            return item
    return None  # unmatched: surfaced, never guessed
