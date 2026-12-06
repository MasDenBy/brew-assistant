"""Map Brewfather API JSON to repository rows (PERSONAL_DATA_PLAN.md §7).

Units (docs: API responses are always metric):
- recipe fermentables: `amount` in kg -> `amount_kg`;
- recipe hops: `amount` in g -> `amount_g`;
- yeasts/miscs carry an explicit `unit` (kept verbatim);
- inventory stock lives in the `inventory` field: kg (fermentables),
  g (hops), the item's `unit` otherwise. `inventory: null` maps to None —
  an untracked item is never coerced to 0 (plan §4.2).

Fields we do not model (equipment, mash, fermentation, water, nutrition,
calculations) survive inside `raw_json` — the source of truth for
re-rendering. Equipment is out of scope (plan §18.2) and is otherwise
ignored.
"""
from __future__ import annotations

import json

# Inventory units by kind when the item itself carries no unit field.
_INVENTORY_UNIT_BY_KIND = {"fermentables": "kg", "hops": "g"}


def recipe_row(api: dict, synced_at: str | None = None) -> dict:
    """One complete recipe object -> a repository row (+ derived lists)."""
    style = api.get("style") or {}
    row = {
        "id": api["_id"],
        "name": api["name"],
        "style_name": style.get("name"),
        "type": api.get("type"),
        "batch_size": api.get("batchSize"),
        "boil_time": api.get("boilTime"),
        "efficiency": api.get("efficiency"),
        "og": api.get("og"),
        "fg": api.get("fg"),
        "abv": api.get("abv"),
        "ibu": api.get("ibu"),
        "color": api.get("color"),
        "updated_at": api.get("updatedAt"),
        "raw_json": json.dumps(api),
        "fermentables": [
            {
                "name": item.get("name"),
                "amount_kg": item.get("amount"),
                "type": item.get("type"),
                "color": item.get("color"),
                "supplier": item.get("supplier"),
            }
            for item in api.get("fermentables") or []
        ],
        "hops": [
            {
                "name": item.get("name"),
                "amount_g": item.get("amount"),
                "use": item.get("use"),
                "time": item.get("time"),
                "time_unit": item.get("timeUnit"),
                "alpha": item.get("alpha"),
            }
            for item in api.get("hops") or []
        ],
        "yeasts": [
            {
                "name": item.get("name"),
                "amount": item.get("amount"),
                "unit": item.get("unit"),
                "form": item.get("form"),
                "lab": item.get("laboratory"),
                "attenuation": item.get("attenuation"),
            }
            for item in api.get("yeasts") or []
        ],
        "miscs": [
            {
                "name": item.get("name"),
                "amount": item.get("amount"),
                "unit": item.get("unit"),
                "use": item.get("use"),
            }
            for item in api.get("miscs") or []
        ],
    }
    if synced_at:
        row["synced_at"] = synced_at
    return row


def inventory_row(api: dict, kind: str) -> dict:
    """One inventory object -> an inventory_items row.

    `amount` is the stock figure from the `inventory` field; None stays None
    ("not tracked in Brewfather", never "you have 0").
    """
    return {
        "id": api["_id"],
        "name": api["name"],
        "amount": api.get("inventory"),
        "unit": api.get("unit") or _INVENTORY_UNIT_BY_KIND.get(kind),
        "alpha": api.get("alpha"),
        "supplier": api.get("supplier"),
        "origin": api.get("origin"),
        # Brewfather names the yeast lab "laboratory"; supplier is often the
        # same value for yeasts, but laboratory is the canonical field.
        "lab": api.get("laboratory"),
        "type": api.get("type"),
        "updated_at": api.get("updatedAt"),
        "raw_json": json.dumps(api),
    }


def inventory_rows(api_items: list[dict], kind: str) -> list[dict]:
    return [inventory_row(item, kind) for item in api_items]
