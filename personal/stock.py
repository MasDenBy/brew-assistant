"""Deterministic stock coverage — ALL arithmetic in code, no model
involvement (PERSONAL_DATA_PLAN.md §10).

Statuses per ingredient line:
- `covered`      on-hand >= required
- `short`        on-hand < required; both amounts and the difference reported
- `untracked`    no inventory item matches (or stock never set):
                 "not tracked in Brewfather" — never "you have 0 g"
- `unit_mismatch`  item exists but units are not comparable (no guessing)

Hop lots with different alpha are covered as a GRAM SUM (a stock fact) with
the alpha spread flagged; bitterness is never recalculated. "What can I
brew?" is ranked by the number of short/untracked lines — deterministic and
testable. Batch-size scaling is deliberately out of MVP (plan §10).
"""
from __future__ import annotations

from dataclasses import dataclass

from personal import matching, repository, render

TOLERANCE = 1e-6

COVERED = "covered"
SHORT = "short"
UNTRACKED = "untracked"
UNIT_MISMATCH = "unit_mismatch"

# kind -> (amount column, expected unit in the local store)
_KIND_SHAPE = {
    "fermentables": ("amount_kg", "kg"),
    "hops": ("amount_g", "g"),
    "yeasts": ("amount", None),
    "miscs": ("amount", None),
}


@dataclass
class LineStatus:
    kind: str
    name: str
    required: float | None
    unit: str | None
    status: str
    on_hand: float | None = None
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.status in (COVERED,)


def row_get(row, key: str):
    """sqlite3.Row access that returns None when the column doesn't exist."""
    try:
        return row[key]
    except (IndexError, KeyError):
        return None


def check_recipe_stock(conn, recipe_row, aliases_by_kind: dict[str, dict] | None = None) -> list[LineStatus]:
    """One LineStatus per ingredient line of the recipe (stated amounts only)."""
    ingredients = repository.recipe_ingredients(conn, recipe_row["id"])
    inventory = {
        kind: repository.list_inventory(conn, kind)
        for kind in _KIND_SHAPE
    }
    aliases_by_kind = aliases_by_kind or {}
    lines: list[LineStatus] = []
    for kind, (amount_col, expected_unit) in _KIND_SHAPE.items():
        aliases = aliases_by_kind.get(kind) or {}
        for row in ingredients.get(kind) or []:
            required = row[amount_col]
            unit = row_get(row, "unit") or expected_unit
            if required is None:
                lines.append(LineStatus(
                    kind, row["name"], None, unit, UNTRACKED,
                    detail="amount not stated in the recipe"))
                continue
            lines.append(_check_line(
                kind, row["name"], float(required), unit,
                inventory[kind], aliases, expected_unit))
    return lines


def _check_line(kind, name, required, unit, items, aliases, expected_unit) -> LineStatus:
    matched = matching.match_item(kind, name, items, aliases)
    if matched is None:
        return LineStatus(kind, name, required, unit, UNTRACKED,
                          detail="not tracked in Brewfather")
    # gather all lots of the same variety (same normalized name): coverage
    # sums grams/kg (a stock fact); alpha spread is flagged, never recomputed
    matched_norm = matching.normalize_name(matched["name"])
    lots = [i for i in items if matching.normalize_name(i["name"]) == matched_norm]
    amounts = [i["amount"] for i in lots]
    if all(a is None for a in amounts):
        return LineStatus(kind, name, required, unit, UNTRACKED,
                          detail="not tracked in Brewfather")
    on_hand = sum(float(a) for a in amounts if a is not None)

    item_unit = matched["unit"] or expected_unit
    if expected_unit and str(item_unit or "").lower() != expected_unit:
        return LineStatus(
            kind, name, required, unit, UNIT_MISMATCH,
            on_hand=on_hand,
            detail=f"stock is in {item_unit!r}, recipe needs {expected_unit!r} — not compared")
    if str(unit or "").lower() != str(item_unit or "").lower() and not expected_unit:
        return LineStatus(
            kind, name, required, unit, UNIT_MISMATCH,
            on_hand=on_hand,
            detail=f"stock unit {item_unit!r} differs from recipe unit {unit!r} — not compared")

    if on_hand + TOLERANCE >= required:
        return LineStatus(kind, name, required, unit, COVERED, on_hand=on_hand,
                          detail=_alpha_spread(kind, lots))
    missing = required - on_hand
    detail = f"{render.fmt_num(missing)} {unit} missing"
    spread = _alpha_spread(kind, lots)
    if spread:
        detail += f"; {spread}"
    return LineStatus(kind, name, required, unit, SHORT, on_hand=on_hand,
                      detail=detail)


def _alpha_spread(kind: str, lots: list) -> str:
    """Hops only: flag differing alphas across lots (never recalculate)."""
    if kind != "hops" or len(lots) < 2:
        return ""
    alphas = sorted({lot["alpha"] for lot in lots if lot["alpha"] is not None})
    if len(alphas) > 1:
        return ("multiple lots with different alpha ("
                + "/".join(render.fmt_num(a) for a in alphas)
                + ") — bitterness not recalculated")
    return ""


def check_spec_stock(conn, spec: dict, aliases_by_kind: dict[str, dict] | None = None) -> list[LineStatus]:
    """Coverage for a DRAFT spec (not yet a recipe row in the store).

    Draft ingredient lines carry generic `amount`/`unit` (already converted
    to metric by the extractor). Unstated amounts are reported, not guessed.
    """
    inventory = {kind: repository.list_inventory(conn, kind) for kind in _KIND_SHAPE}
    aliases_by_kind = aliases_by_kind or {}
    lines: list[LineStatus] = []
    for kind, (_, expected_unit) in _KIND_SHAPE.items():
        aliases = aliases_by_kind.get(kind) or {}
        for line in spec.get(kind) or []:
            required = line.get("amount")
            name = str(line.get("name") or "").strip()
            if not name:
                continue
            if required is None:
                lines.append(LineStatus(
                    kind, name, None, line.get("unit") or expected_unit,
                    UNTRACKED, detail="amount not stated in the recipe"))
                continue
            lines.append(_check_line(
                kind, name, float(required), line.get("unit") or expected_unit,
                inventory[kind], aliases, expected_unit))
    return lines


def render_coverage(lines: list[LineStatus]) -> str:
    """Compact coverage table for prompt/UI (NUMBER SAFETY: quoting these
    lines verbatim is allowed; the model must not recompute them)."""
    if not lines:
        return "no ingredient lines to check"
    out = []
    for line in lines:
        if line.status == UNTRACKED:
            out.append(f"- {line.name}: not tracked in Brewfather")
            continue
        if line.status == UNIT_MISMATCH:
            out.append(f"- {line.name}: unit mismatch — {line.detail}")
            continue
        on_hand = f"{render.fmt_num(line.on_hand)} {line.unit}"
        if line.status == COVERED:
            out.append(f"- {line.name}: covered ({on_hand} on hand)")
        else:  # short
            out.append(
                f"- {line.name}: SHORT (needs {render.fmt_num(line.required)} "
                f"{line.unit}, you have {on_hand}, {line.detail})")
    return "\n".join(out)


def rank_brewable(conn, aliases_by_kind: dict[str, dict] | None = None) -> list[dict]:
    """Active recipes ranked by coverage: fewest short/untracked lines first.

    Deterministic; no LLM. Untracked counts as a gap the user must resolve,
    weighted the same as a shortage (both block a brew session).
    """
    ranked = []
    for recipe in repository.recent_recipes(conn, limit=1000):
        lines = check_recipe_stock(conn, recipe, aliases_by_kind)
        short = sum(1 for l in lines if l.status == SHORT)
        untracked = sum(1 for l in lines if l.status == UNTRACKED)
        mismatch = sum(1 for l in lines if l.status == UNIT_MISMATCH)
        covered = sum(1 for l in lines if l.status == COVERED)
        ranked.append({
            "recipe_id": recipe["id"], "name": recipe["name"],
            "covered": covered, "short": short,
            "untracked": untracked, "unit_mismatch": mismatch,
            "gaps": short + untracked,
        })
    ranked.sort(key=lambda r: (r["gaps"], r["unit_mismatch"], r["name"]))
    return ranked
