"""The three model-initiated tools — bounded, read-only, flat-argument
(PERSONAL_DATA_PLAN.md §9.2, §9.5).

Deliberately ABSENT from this module: sync, Brewfather create/update/delete,
inventory adjustment, batch/equipment reads. `draft_recipe` is invoked by the
import UI (W5/W6), never bound as a chat tool. The model cannot write —
there is no write tool to call, and every handler opens the SQLite store
read-only.

Interface-stability rules applied (plan §9.5): task-level tools with
verb-noun names, flat required args, enums where choices exist, compact
typed outputs, structured error text (never a raise into the UI).
"""
from __future__ import annotations

from personal import db, prefetch, render

# Flat, required args + enums; no nested objects, no unions, no free ids.
TOOL_SCHEMAS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "search_my_data",
            "description": "Search the user's own synced Brewfather data: "
                           "inventory items or stored recipes by name.",
            "parameters": {
                "type": "object",
                "properties": {
                    "scope": {
                        "type": "string",
                        "enum": ["inventory", "recipes"],
                        "description": "Which part of the data to search.",
                    },
                    "query": {
                        "type": "string",
                        "description": "Name tokens to filter by "
                                       "(empty lists everything).",
                    },
                },
                "required": ["scope"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_my_recipe",
            "description": "Fetch one of the user's synced recipes by name "
                           "(partial names match), with its ingredients.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Recipe name or part of it.",
                    },
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_recipe_stock",
            "description": "Check the user's stock against one of their "
                           "recipes: covered, short, or not tracked per "
                           "ingredient.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Recipe name or part of it.",
                    },
                },
                "required": ["name"],
            },
        },
    },
]

TOOL_NAMES = {s["function"]["name"] for s in TOOL_SCHEMAS}


def execute(name: str, args: dict | None, db_path: str | None = None) -> str:
    """Run one tool; ALWAYS returns text (wrapped user data), never raises.

    Errors come back as structured error text for the model — a failing tool
    must not surface as a UI exception (plan §9.2).
    """
    try:
        if name not in TOOL_NAMES:
            return render.wrap_user_data(
                f"error: unknown tool {name!r}; available tools: "
                + ", ".join(sorted(TOOL_NAMES))
            )
        args = args or {}
        try:
            with db.connect(db_path) as conn:
                if name == "search_my_data":
                    return _search(conn, args)
                if name == "get_my_recipe":
                    return _get_recipe(conn, args.get("name"))
                if name == "check_recipe_stock":
                    return _stock(conn, args.get("name"))
                return render.wrap_user_data(f"error: unhandled tool {name!r}")
        except FileNotFoundError:
            return render.wrap_user_data(
                "error: no personal data synced yet — tell the user to sync "
                "their Brewfather data first"
            )
    except Exception as exc:  # noqa: BLE001 — errors are text, not UI crashes
        return render.wrap_user_data(f"error: {type(exc).__name__}: {exc}")


def _search(conn, args: dict) -> str:
    scope = str(args.get("scope", ""))
    query = str(args.get("query", "") or "")
    if scope == "inventory":
        items = repository_list_inventory(conn)
        if query:
            tokens = [t for t in query.lower().split() if t]
            items = [i for i in items if any(t in str(i["name"]).lower() for t in tokens)]
        text, _ = prefetch._render_inventory(items)
        if not items:
            text = f"no inventory items matched {query!r}"
        return render.wrap_user_data(text)
    if scope == "recipes":
        if query:
            rows = prefetch._match_recipes(conn, query, limit=5)
        else:
            rows = db_recent_recipes(conn)
        if not rows:
            return render.wrap_user_data(f"no recipes matched {query!r}")
        lines = [
            f"- {r['name']} ({r['type'] or 'type?'}, {r['style_name'] or 'no style'}, "
            f"{render.neutralize_brackets(_brief(r))})"
            for r in rows
        ]
        return render.wrap_user_data(
            "recipes (from your Brewfather sync):\n" + "\n".join(lines))
    return render.wrap_user_data(
        f"error: scope must be 'inventory' or 'recipes', got {scope!r}")


def _get_recipe(conn, name) -> str:
    name = str(name or "").strip()
    if not name:
        return render.wrap_user_data("error: recipe name is required")
    rows = prefetch._match_recipes(conn, name, limit=1)
    if not rows:
        return render.wrap_user_data(
            f"no recipe named {name!r} in your Brewfather data")
    text, _ = prefetch._render_recipe(
        rows[0], prefetch.repository.recipe_ingredients(conn, rows[0]["id"]))
    return render.wrap_user_data(
        "recipe (from your Brewfather sync):\n" + text)


def _stock(conn, name) -> str:
    name = str(name or "").strip()
    if not name:
        return render.wrap_user_data("error: recipe name is required")
    rows = prefetch._match_recipes(conn, name, limit=1)
    if not rows:
        return render.wrap_user_data(
            f"no recipe named {name!r} in your Brewfather data")
    # W5 swaps this for personal/stock.check_recipe_stock (deterministic
    # coverage table); the model must never do the arithmetic itself.
    text, _ = prefetch._stock_check(conn, name)
    return render.wrap_user_data(text)


# Small indirections so tests can monkeypatch store reads cleanly.
def repository_list_inventory(conn):
    from personal import repository
    return repository.list_inventory(conn)


def db_recent_recipes(conn, limit: int = 5):
    from personal import repository
    return repository.recent_recipes(conn, limit=limit)


def _brief(row) -> str:
    bits = []
    if row["batch_size"] is not None:
        bits.append(f"{row['batch_size']} L")
    if row["og"] is not None:
        bits.append(f"OG {row['og']}")
    return ", ".join(bits) or "no stats"
