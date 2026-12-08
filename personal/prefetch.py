"""Deterministic prefetch: classify the question, inject personal context.

A 7B model is not a reliable router (the disambiguation work already proved
prompt-only control unstable), so personal data reaches the prompt WITHOUT
any model decision (PERSONAL_DATA_PLAN.md §9.1):

- the question plus the recent user turns is classified by keyword sets into
  one intent;
- the matching context is built from the local SQLite store, wrapped as
  untrusted user data, and capped at `agent.personal_context_max_chars`;
- the model may refine with tools later (W4) — prefetch carries the common
  intents so answers survive models without tool support.

Recipe-paste detection joins in W5, when the extractor exists. The
stock_check intent currently renders the recipe's ingredient lines next to
the relevant inventory; the deterministic coverage table replaces it in W5
when `personal/stock.py` lands.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

from config import brewfather_settings, load_config
from personal import db, repository, render

# ---- intent classification (pure keyword sets; unit-tested, no model) ----

CREATE_WORDS = ("create", "add", "send", "save", "upload", "push")
STOCK_CHECK_WORDS = (
    "enough", "can i brew", "what can i brew", "coverage", "short on",
    "check my stock", "stock check", "running low",
)
RECIPE_LOOKUP_WORDS = (
    "my recipe", "my recipes", "my house", "what was my", "which recipe",
    "my brew", "i brewed", "have i brewed", "did i brew",
)
INVENTORY_WORDS = (
    "inventory", "in stock", "my stock", "what do i have", "do i have",
    "on hand", "what hops do i have", "what yeasts do i have",
    "what malts do i have", "what malt do i have", "how much",
)
IMPORT_ASK_WORDS = (
    "import", "add this recipe", "make a draft", "draft this",
    "start a draft", "what do i need", "check my stock", "can i brew this",
    "help me brew this", "i want to brew this",
)


def import_ask(text: str) -> bool:
    """True only for an explicit recipe-import/stock/brew request.

    This examines the CURRENT message, not expanded dialogue history. Routing
    with `looks_like_recipe`, active drafts, and `classify(...) == "create"`
    belongs to the chat caller. Punctuation is normalized to spaces and
    phrases match whole tokens, so "important" is not an import request.
    """
    q = " ".join((text or "").lower().split())
    q = " ".join(re.sub(r"[^\w]+", " ", q).split())
    if not q:
        return False
    padded = f" {q} "
    return any(f" {phrase} " in padded for phrase in IMPORT_ASK_WORDS)


def classify(text: str) -> str | None:
    """One of inventory | recipe_lookup | stock_check | create, or None.

    Priority order matters: "do I have enough for my House IPA" mentions
    both stock ("enough") and a recipe, and stock coverage is the intent to
    serve. "create this recipe in Brewfather" wins over everything (it must
    never answer from data; it points at the Import flow).
    """
    q = " ".join((text or "").lower().split())
    if not q:
        return None
    if "brewfather" in q and any(w in q for w in CREATE_WORDS):
        return "create"
    if any(w in q for w in STOCK_CHECK_WORDS):
        return "stock_check"
    if any(w in q for w in RECIPE_LOOKUP_WORDS):
        return "recipe_lookup"
    if any(w in q for w in INVENTORY_WORDS):
        return "inventory"
    return None


# The last user turns feed classification too (deep anaphora: "how much of
# it is left?" after an inventory question). Same cap as rag.MAX_QUERY_TURNS.
MAX_CLASSIFY_TURNS = 3


def _combined_question(question: str, history: list[tuple[str, str]] | None) -> str:
    user_turns = [
        content for role, content in (history or [])
        if role == "user" and content
    ][-MAX_CLASSIFY_TURNS:]
    return " ".join([*user_turns, question]).lower()


@dataclass
class PersonalContext:
    """Rendered personal context + everything the UI panel needs."""

    intent: str
    text: str                              # <user_data>-wrapped, capped
    records: list[dict] = field(default_factory=list)   # for the "Your data" panel
    caption: str | None = None             # freshness line for the UI


# ------------------------------------------------- recipe paste detection --
# Deterministic trigger (plan §11.1): a message is treated as a pasted
# recipe when it is long enough and carries SEVERAL recipe signals —
# ingredient amounts with units, OG/FG/IBU/ABV stats, and process words.
# Unit-tested; never a model decision. BeerXML upload is deferred; pasted
# plain text is the only MVP intake.

_UNIT_AMOUNT_RE = re.compile(
    r"\d+(?:\.\d+|/\d+)?\s*"
    r"(?:lbs?|pounds?|ounces?|oz|kilograms?|kg|grams?|g|"
    r"liters?|litres?|ml|gallons?|gal|quarts?|qt|pints?|pt|"
    r"cups?|tsp|tbsp|teaspoons?|tablespoons?|pkg|packages?)\b",
    re.IGNORECASE,
)
_STATS_RE = re.compile(r"\b(OG|FG|IBU|ABV|SRM)\b")
_PROCESS_WORDS = (
    "mash", "sparge", "boil", "knockout", "pitch", "ferment",
    "package", "prime", "steep", "chill", "dry hop",
)
_MIN_RECIPE_CHARS = 200


def looks_like_recipe(text: str) -> bool:
    """True when the message looks like a pasted recipe, not a question."""
    if not text or len(text.strip()) < _MIN_RECIPE_CHARS:
        return False
    lowered = text.lower()
    signals = 0
    if len(set(_UNIT_AMOUNT_RE.findall(text))) >= 2:
        signals += 1
    if _STATS_RE.search(text):
        signals += 1
    if sum(1 for word in _PROCESS_WORDS if word in lowered) >= 2:
        signals += 1
    return signals >= 2


# ------------------------------------------------------------- rendering ---
def _short_date(iso: str | None) -> str:
    if not iso:
        return ""
    return iso[:10]


def _fmt_num(value) -> str:
    """Compact number formatting (delegates to render.fmt_num)."""
    return render.fmt_num(value)


def _fmt_amount(amount: float | None, unit: str | None) -> str:
    if amount is None:
        return "not tracked"
    return f"{_fmt_num(amount)} {unit}" if unit else _fmt_num(amount)


def _render_inventory(items: list) -> tuple[str, list[dict]]:
    """Active inventory grouped by kind, compact, with brewer context.

    A name alone is not enough context for a brewer: malts are identified by
    their supplier, yeasts by their laboratory, hops by their origin. Missing
    values are simply omitted (never invented).
    """
    by_kind: dict[str, list] = {}
    for item in items:
        by_kind.setdefault(item["kind"], []).append(item)
    lines, records = [], []
    for kind in ("hops", "fermentables", "yeasts", "miscs"):
        rows = by_kind.get(kind) or []
        if not rows:
            continue
        parts = []
        for item in rows:
            bits = [_fmt_amount(item["amount"], item["unit"])]
            if item["alpha"] is not None:
                bits.append(f"alpha {_fmt_num(item['alpha'])}")
            context = _item_context(item)
            if context:
                bits.append(context)
            if item["type"]:
                bits.append(str(item["type"]).lower())
            when = _short_date(item["updated_at"])
            if when:
                bits.append(f"updated {when}")
            parts.append(f"{item['name']} ({', '.join(bits)})")
            records.append({
                "kind": kind, "name": item["name"], "id": item["id"],
                "detail": _fmt_amount(item["amount"], item["unit"]),
            })
        lines.append(f"- {kind}: " + "; ".join(parts))
    header = "inventory (from your Brewfather sync):"
    return "\n".join([header, *lines]), records


def _item_context(item) -> str | None:
    """Supplier/lab/origin label for one inventory item, by kind."""
    keys = {
        "fermentables": ("supplier",),
        "yeasts": ("lab", "supplier"),
        "hops": ("origin", "supplier"),
        "miscs": ("supplier",),
    }.get(item["kind"], ())
    for key in keys:
        value = item[key] if key in item.keys() else None
        if value:
            return f"{key} {value}"
    return None


def _render_recipe(row, ingredients: dict[str, list]) -> tuple[str, list[dict]]:
    """One recipe + its ingredient lines, compact."""
    bits = []
    if row["type"]:
        bits.append(row["type"])
    if row["style_name"]:
        bits.append(row["style_name"])
    if row["batch_size"] is not None:
        bits.append(f"{row['batch_size']} L")
    if row["og"] is not None:
        bits.append(f"OG {row['og']}")
    when = _short_date(row["updated_at"])
    if when:
        bits.append(f"updated {when}")
    lines = [f"- {row['name']} ({', '.join(bits)})" if bits else f"- {row['name']}"]

    def render_items(label, rows, fmt):
        if not rows:
            return
        parts = [fmt(r) for r in rows]
        lines.append(f"  {label}: " + "; ".join(parts))

    render_items(
        "fermentables", ingredients.get("fermentables") or [],
        lambda r: f"{r['name']} {_fmt_amount(r['amount_kg'], 'kg')}",
    )
    render_items(
        "hops", ingredients.get("hops") or [],
        lambda r: f"{r['name']} {_fmt_amount(r['amount_g'], 'g')}"
                  + (f" alpha {_fmt_num(r['alpha'])}" if r["alpha"] is not None else "")
                  + (f" ({r['use']}" + (f" {int(r['time'])} {r['time_unit']}" if r["time"] else "") + ")" if r["use"] else ""),
    )
    render_items(
        "yeasts", ingredients.get("yeasts") or [],
        lambda r: f"{r['name']} {_fmt_amount(r['amount'], r['unit'])}",
    )
    render_items(
        "miscs", ingredients.get("miscs") or [],
        lambda r: f"{r['name']} {_fmt_amount(r['amount'], r['unit'])}",
    )
    record = {
        "kind": "recipe", "name": row["name"], "id": row["id"],
        "detail": ", ".join(bits),
    }
    return "\n".join(lines), [record]


def _freshness(conn, warn_after_minutes: float) -> str | None:
    """'your Brewfather data · synced 23 min ago · 3 recipes, 7 items'."""
    states = repository.list_sync_state(conn)
    successes = [
        s["last_success_at"] for s in states if s["last_success_at"]
    ]
    if not successes:
        return None
    oldest = min(datetime.fromisoformat(s) for s in successes)
    if oldest.tzinfo is None:
        oldest = oldest.replace(tzinfo=timezone.utc)
    age_minutes = (datetime.now(timezone.utc) - oldest).total_seconds() / 60
    caption = f"your Brewfather data · synced {render.humanize_age(age_minutes)}"
    recipe_count = conn.execute(
        "SELECT COUNT(*) FROM recipes WHERE deleted_at IS NULL").fetchone()[0]
    item_count = conn.execute(
        "SELECT COUNT(*) FROM inventory_items WHERE deleted_at IS NULL").fetchone()[0]
    caption += f" · {recipe_count} recipes, {item_count} items"
    if age_minutes > warn_after_minutes:
        caption += f" · data is stale — consider Sync now"
    return caption


# ----------------------------------------------------------------- build ---

def build(
    question: str,
    history: list[tuple[str, str]] | None = None,
    cfg: dict | None = None,
    db_path: str | None = None,
) -> PersonalContext | None:
    """Personal context for this question, or None when there is none.

    Returns None (the ordinary-chat path is untouched) when: the integration
    is disabled, no local DB exists yet, or the question classifies to no
    personal intent. Recipe-paste detection (W5) is NOT gated and lives
    outside this function.
    """
    cfg = cfg or load_config()
    settings = brewfather_settings(cfg)
    if not settings["enabled"]:
        return None
    try:
        with db.connect(db_path) as conn:
            pass  # existence probe; connect() raises FileNotFoundError
    except FileNotFoundError:
        return None

    intent = classify(_combined_question(question, history))
    if intent is None:
        return None

    context = PersonalContext(intent=intent, text="")
    with db.connect(db_path) as conn:
        context.caption = _freshness(conn, settings["sync"]["warn_after_minutes"])
        if intent == "inventory":
            raw, context.records = _render_inventory(repository.list_inventory(conn))
            context.text = raw
        elif intent == "recipe_lookup":
            context.text, context.records = _recipe_lookup(conn, question)
        elif intent == "stock_check":
            context.text, context.records = _stock_check(conn, question)
        elif intent == "create":
            context.text = (
                "The user asked to create a recipe in Brewfather. The chat "
                "cannot write to Brewfather. Import a recipe in chat first "
                "(paste it and ask me to import it), then ask to create it."
            )

    # Cap the raw text FIRST, then envelope it — truncation must never cut
    # the closing </user_data> tag. The envelope's ~30 chars are budgeted.
    max_chars = int((cfg.get("agent") or {}).get("personal_context_max_chars", 4500))
    context.text = render.wrap_user_data(render.truncate(context.text, max_chars - 40))
    return context


def _question_tokens(question: str) -> str:
    """Content tokens of the question for name matching (stopwords dropped)."""
    from rag import _tokens  # reuse the stopword/singular rules
    return " ".join(sorted(_tokens(question)))


def _match_recipes(conn, question: str, limit: int = 1) -> list:
    """Name-match recipes from the question's content tokens.

    The every-token AND match is tried first ("house ipa" must match
    "House IPA"); when a generic token (e.g. "enough") breaks it, single
    tokens (longest first) are tried before giving up — never a fuzzy guess.
    """
    tokens = _question_tokens(question).split()
    if not tokens:
        return []
    rows = repository.find_recipes(conn, " ".join(tokens), limit=limit)
    if rows:
        return rows
    for token in sorted(tokens, key=len, reverse=True):
        rows = repository.find_recipes(conn, token, limit=limit)
        if rows:
            return rows
    return []


def _recipe_lookup(conn, question: str) -> tuple[str, list[dict]]:
    rows = _match_recipes(conn, question, limit=3)
    if not rows:
        rows = repository.recent_recipes(conn, limit=5)
        if not rows:
            return ("your recipes (from your Brewfather sync): none stored", [])
    lines, records = [], []
    for row in rows:
        text, recs = _render_recipe(row, repository.recipe_ingredients(conn, row["id"]))
        lines.append(text)
        records.extend(recs)
    return "your recipes (from your Brewfather sync):\n" + "\n".join(lines), records


def _stock_check(conn, question: str) -> tuple[str, list[dict]]:
    """Recipe + inventory side by side.

    W5 replaces this with the deterministic coverage table
    (personal/stock.check_recipe_stock); the model must never do the
    arithmetic itself (NUMBER SAFETY carve-out, plan §9.3).
    """
    rows = _match_recipes(conn, question, limit=1)
    recipe_lines, records = [], []
    if rows:
        text, recs = _render_recipe(
            rows[0], repository.recipe_ingredients(conn, rows[0]["id"]))
        recipe_lines.append(text)
        records.extend(recs)
    else:
        recipe_lines.append("(no recipe in your Brewfather data matched the question)")
    inv_text, inv_records = _render_inventory(repository.list_inventory(conn))
    records.extend(inv_records)
    return (
        "recipe (from your Brewfather sync):\n" + "\n".join(recipe_lines)
        + "\n\n" + inv_text
    ), records
