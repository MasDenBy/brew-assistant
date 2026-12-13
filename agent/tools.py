"""Bounded model tools with flat arguments (PERSONAL_DATA_PLAN.md §9.2/§9.5).

The three personal-data tools are remote-read-only. The sole model-write
exception is `edit_draft`: validated edits to the server-selected ACTIVE LOCAL
recipe draft, bound only in import mode. Deliberately absent are sync,
Brewfather create/update/delete, inventory adjustment, and batch/equipment
reads. The model can never select a draft id or reach a remote write.

Interface-stability rules applied (plan §9.5): task-level tools with
verb-noun names, flat required args, enums where choices exist, compact
typed outputs, structured error text (never a raise into the UI).
"""
from __future__ import annotations

import json

from personal import db, draft_ops, prefetch, render, repository

# Flat, required args + enums; no nested objects, no unions, no free ids.
READ_TOOL_SCHEMAS: list[dict] = [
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

EDIT_DRAFT_SCHEMA = {
    "type": "function",
    "function": {
        "name": "edit_draft",
        "description": "Apply one explicitly requested correction to the active "
                       "LOCAL recipe draft. This cannot create or modify anything "
                       "in Brewfather. Prefer one call at a time; amount values "
                       "may include their unit, for example '100 g'.",
        "parameters": {
            "type": "object",
            "properties": {
                "op": {
                    "type": "string",
                    "enum": list(draft_ops.OPS),
                    "description": "Which validated local draft operation to apply.",
                },
                "kind": {
                    "type": "string",
                    "enum": list(draft_ops.KINDS),
                    "description": "Ingredient list for add/update/remove line operations.",
                },
                "name": {
                    "type": "string",
                    "description": "Ingredient line name to add, update, or remove.",
                },
                "field": {
                    "type": "string",
                    "enum": [
                        "name", "style", "type", "batch_size_l", "boil_time_min",
                        "efficiency_pct", "source_attribution", "amount", "unit",
                        "use", "time", "time_unit", "alpha", "form", "lab", "original",
                    ],
                    "description": "Header or line field to change where required.",
                },
                "value": {
                    "type": "string",
                    "description": "New field value; amount may include a unit.",
                },
            },
            "required": ["op"],
        },
    },
}
TOOL_SCHEMAS = [*READ_TOOL_SCHEMAS, EDIT_DRAFT_SCHEMA]
TOOL_NAMES = {s["function"]["name"] for s in TOOL_SCHEMAS}


def execute(
    name: str,
    args: dict | None,
    db_path: str | None = None,
    draft_id: int | None = None,
) -> str:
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
        if name == "edit_draft" and (
            not isinstance(draft_id, int) or isinstance(draft_id, bool) or draft_id <= 0
        ):
            return render.wrap_user_data(
                "error: no active local draft; paste a recipe and ask to import it first"
            )
        args = args or {}
        try:
            with db.connect(db_path) as conn:
                if name == "edit_draft":
                    db.init_db(conn)  # upgrades pre-ops_log DBs before the first edit
                    conn.commit()     # migration/setup is separate from the edit transaction
                    return _edit_draft(conn, args, draft_id)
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


def _edit_draft(conn, args: dict, draft_id: int) -> str:
    """Validated local-draft write; serialized against the UI create claim."""
    conn.execute("BEGIN IMMEDIATE")
    row = repository.get_draft(conn, draft_id)
    if row is None:
        return render.wrap_user_data("error: active draft not found")
    if row["status"] == "created" or (
        row["brewfather_id"] and row["brewfather_id"] != "pending"
    ):
        return render.wrap_user_data(
            f"error: draft {draft_id} is already created; no edits were made"
        )
    if row["brewfather_id"] == "pending":
        return render.wrap_user_data(
            "error: draft creation is in progress; no edits were made"
        )
    try:
        before = json.loads(row["spec_json"])
        ops_log = json.loads(row["ops_log"] or "[]")
    except (TypeError, json.JSONDecodeError) as exc:
        return render.wrap_user_data(f"error: stored draft is unreadable: {exc}")
    if not isinstance(ops_log, list):
        return render.wrap_user_data("error: stored draft ops_log is not a list")

    after, error = draft_ops.apply(before, args)
    if error:
        return render.wrap_user_data(error)
    if draft_ops.is_noop(before, after, args):
        # A no-op request ("change the style" to the CURRENT value): tell the
        # model plainly instead of echoing "changed X -> X". Nothing is
        # persisted and no change is recorded (applied_change stays None).
        return render.wrap_user_data(
            "no change: the draft already had these values; nothing was saved\n"
            + draft_ops.render_draft_summary(after)
        )
    at = repository.utcnow()
    entry = draft_ops.make_log_entry(before, after, args, at=at)
    status = "validated" if draft_ops.validatable(after) else "draft"
    repository.update_draft(
        conn, draft_id, spec=after, ops_log=[*ops_log, entry],
        status=status, error=None,
    )
    output = (
        f"change: {entry['change']}\n"
        f"draft status: {status}\n"
        + draft_ops.render_draft_summary(after)
    )
    return render.wrap_user_data(output)


def applied_change(output: str) -> str | None:
    """Read the structured change prefix emitted only by `_edit_draft`."""
    if not output.startswith("<user_data>\nchange: "):
        return None
    return output.splitlines()[1].removeprefix("change: ").strip() or None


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
