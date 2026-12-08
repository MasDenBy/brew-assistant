"""Typed access layer over the personal SQLite store — all SQL lives here.

Every function takes a connection from `personal.db.connect()` so callers can
compose several calls into one transaction (the sync provider wraps a whole
resource pass in one). No function here opens a socket or touches Chroma:
personal records are relational and never embedded.

Rows are plain dicts keyed like the table columns. `sqlite3.Row` objects come
back out, so callers read fields by name.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone

RECIPE_COLS = (
    "id", "name", "style_name", "type", "batch_size", "boil_time",
    "efficiency", "og", "fg", "abv", "ibu", "color", "updated_at", "raw_json",
)

# Derived ingredient tables, keyed by the mapped-row key; rebuilt (delete +
# insert) inside the same transaction as the recipe upsert. `position` is
# assigned from list order.
DERIVED_TABLES: dict[str, tuple[str, tuple[str, ...]]] = {
    "fermentables": ("recipe_fermentables", ("name", "amount_kg", "type", "color", "supplier")),
    "hops": ("recipe_hops", ("name", "amount_g", "use", "time", "time_unit", "alpha")),
    "yeasts": ("recipe_yeasts", ("name", "amount", "unit", "form", "lab", "attenuation")),
    "miscs": ("recipe_miscs", ("name", "amount", "unit", "use")),
}

INVENTORY_COLS = (
    "name", "amount", "unit", "alpha", "supplier", "origin", "lab",
    "type", "updated_at", "raw_json",
)

DRAFT_STATUSES = ("draft", "validated", "created", "failed")


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------- recipes ---

def upsert_recipe(conn: sqlite3.Connection, recipe: dict) -> None:
    """Insert or refresh one recipe and rebuild its derived ingredient rows.

    `recipe` maps column names (RECIPE_COLS) plus optional `fermentables`,
    `hops`, `yeasts`, `miscs` lists (dicts keyed like the derived table
    columns, in recipe order) and may carry `synced_at`. Everything happens
    in the caller's transaction, so a re-upsert never duplicates rows.
    """
    row = {key: recipe[key] for key in RECIPE_COLS if key in recipe}
    row["synced_at"] = recipe.get("synced_at") or utcnow()
    columns = ", ".join(row)
    placeholders = ", ".join("?" for _ in row)
    updates = ", ".join(f"{c} = excluded.{c}" for c in row if c != "id")
    conn.execute(
        f"INSERT INTO recipes ({columns}) VALUES ({placeholders}) "
        f"ON CONFLICT(id) DO UPDATE SET {updates}",
        list(row.values()),
    )
    recipe_id = recipe["id"]
    for key, (table, cols) in DERIVED_TABLES.items():
        conn.execute(f"DELETE FROM {table} WHERE recipe_id = ?", (recipe_id,))
        for position, item in enumerate(recipe.get(key) or []):
            values = {c: item.get(c) for c in cols}
            conn.execute(
                f"INSERT INTO {table} (recipe_id, position, {', '.join(cols)}) "
                f"VALUES (?, ?, {', '.join('?' for _ in cols)})",
                (recipe_id, position, *values.values()),
            )


def soft_delete_absent_recipes(conn: sqlite3.Connection, keep_ids: list[str]) -> int:
    """Mark active recipes absent from a *successful* pass as deleted.

    Never hard-deletes. The provider only calls this after a fully successful
    pass — a failed pass leaves the last good snapshot untouched.
    """
    return _soft_delete_absent(conn, "recipes", keep_ids)


def get_recipe(conn: sqlite3.Connection, recipe_id: str) -> sqlite3.Row | None:
    row = conn.execute(
        "SELECT * FROM recipes WHERE id = ? AND deleted_at IS NULL", (recipe_id,)
    ).fetchone()
    return row


def find_recipes(conn: sqlite3.Connection, query: str, limit: int = 5) -> list[sqlite3.Row]:
    """Active recipes whose name contains every query token (case-insensitive)."""
    tokens = [t for t in query.lower().split() if t]
    if not tokens:
        return []
    where = " AND ".join("lower(name) LIKE ?" for _ in tokens)
    args = [f"%{t}%" for t in tokens] + [limit]
    return conn.execute(
        f"SELECT * FROM recipes WHERE deleted_at IS NULL AND {where} "
        f"ORDER BY updated_at DESC, id DESC LIMIT ?",
        args,
    ).fetchall()


def recent_recipes(conn: sqlite3.Connection, limit: int = 5) -> list[sqlite3.Row]:
    """Active recipes, most recently edited (then id) first."""
    return conn.execute(
        "SELECT * FROM recipes WHERE deleted_at IS NULL "
        "ORDER BY updated_at DESC, id DESC LIMIT ?",
        (limit,),
    ).fetchall()


def recipe_ingredients(conn: sqlite3.Connection, recipe_id: str) -> dict[str, list[sqlite3.Row]]:
    """Derived ingredient rows of one recipe, keyed like the mapped-row keys."""
    out: dict[str, list[sqlite3.Row]] = {}
    for key, (table, _) in DERIVED_TABLES.items():
        out[key] = conn.execute(
            f"SELECT * FROM {table} WHERE recipe_id = ? ORDER BY position",
            (recipe_id,),
        ).fetchall()
    return out


# -------------------------------------------------------------- inventory ---

def upsert_inventory_items(conn: sqlite3.Connection, kind: str, items: list[dict]) -> int:
    """Insert or refresh inventory items of one kind; returns the item count.

    `amount` is the stock figure. A missing/absent stock value must arrive as
    None and stays None — an untracked item is never coerced to 0.
    """
    count = 0
    for item in items:
        row = {key: item.get(key) for key in INVENTORY_COLS}
        conn.execute(
            "INSERT INTO inventory_items (id, kind, "
            + ", ".join(INVENTORY_COLS)
            + ") VALUES (?, ?, "
            + ", ".join("?" for _ in INVENTORY_COLS)
            + ") ON CONFLICT(id) DO UPDATE SET "
            + ", ".join(f"{c} = excluded.{c}" for c in ("kind", *INVENTORY_COLS)),
            (item["id"], kind, *row.values()),
        )
        count += 1
    return count


def soft_delete_absent_inventory(
    conn: sqlite3.Connection, kind: str, keep_ids: list[str]
) -> int:
    """Mark active items of `kind` absent from a *successful* pass as deleted."""
    return _soft_delete_absent(conn, "inventory_items", keep_ids, kind=kind)


def list_inventory(
    conn: sqlite3.Connection, kind: str | None = None
) -> list[sqlite3.Row]:
    """Active inventory items, optionally scoped to one kind."""
    if kind:
        return conn.execute(
            "SELECT * FROM inventory_items WHERE kind = ? AND deleted_at IS NULL "
            "ORDER BY name",
            (kind,),
        ).fetchall()
    return conn.execute(
        "SELECT * FROM inventory_items WHERE deleted_at IS NULL ORDER BY kind, name"
    ).fetchall()


def inventory_counts(conn: sqlite3.Connection) -> dict[str, int]:
    """Active item count per kind (empty kinds omitted)."""
    rows = conn.execute(
        "SELECT kind, COUNT(*) AS n FROM inventory_items "
        "WHERE deleted_at IS NULL GROUP BY kind"
    ).fetchall()
    return {row["kind"]: row["n"] for row in rows}


# ---------------------------------------------------------------- aliases ---

def add_alias(
    conn: sqlite3.Connection,
    kind: str,
    alias_norm: str,
    canonical_norm: str,
    source: str = "manual",
) -> None:
    """Record a learned ingredient identity (only via explicit user confirm)."""
    conn.execute(
        "INSERT INTO ingredient_aliases (kind, alias_norm, canonical_norm, source) "
        "VALUES (?, ?, ?, ?) "
        "ON CONFLICT(kind, alias_norm) DO UPDATE SET "
        "canonical_norm = excluded.canonical_norm, source = excluded.source",
        (kind, alias_norm, canonical_norm, source),
    )


def get_alias(
    conn: sqlite3.Connection, kind: str, alias_norm: str
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM ingredient_aliases WHERE kind = ? AND alias_norm = ?",
        (kind, alias_norm),
    ).fetchone()


def list_aliases(conn: sqlite3.Connection, kind: str | None = None) -> list[sqlite3.Row]:
    if kind:
        return conn.execute(
            "SELECT * FROM ingredient_aliases WHERE kind = ? ORDER BY alias_norm",
            (kind,),
        ).fetchall()
    return conn.execute(
        "SELECT * FROM ingredient_aliases ORDER BY kind, alias_norm"
    ).fetchall()


# ----------------------------------------------------------------- drafts ---

def create_draft(
    conn: sqlite3.Connection,
    *,
    source_kind: str,
    source_ref: str | None,
    source_text: str | None,
    spec: dict,
    status: str = "draft",
) -> int:
    """Store a new local draft (spec is the extracted recipe spec dict)."""
    now = utcnow()
    cursor = conn.execute(
        "INSERT INTO recipe_drafts (created_at, updated_at, status, source_kind, "
        "source_ref, source_text, spec_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (now, now, status, source_kind, source_ref, source_text, json.dumps(spec)),
    )
    return int(cursor.lastrowid)


def update_draft(conn: sqlite3.Connection, draft_id: int, **fields) -> None:
    """Patch editable draft fields; unknown keys are rejected, not ignored."""
    allowed = {"status", "spec", "validation", "ops_log", "brewfather_id", "error"}
    unknown = set(fields) - allowed
    if unknown:
        raise ValueError(f"unknown draft fields: {sorted(unknown)}")
    if "status" in fields and fields["status"] not in DRAFT_STATUSES:
        raise ValueError(
            f"unknown status {fields['status']!r}; known: {DRAFT_STATUSES}")
    columns, values = [], []
    if "spec" in fields:
        columns.append("spec_json")
        values.append(json.dumps(fields["spec"]))
    if "validation" in fields:
        columns.append("validation_json")
        values.append(json.dumps(fields["validation"]))
    if "ops_log" in fields:
        columns.append("ops_log")
        values.append(json.dumps(fields["ops_log"]))
    for name, column in (("status", "status"), ("brewfather_id", "brewfather_id"),
                         ("error", "error")):
        if name in fields:
            columns.append(column)
            values.append(fields[name])
    if not columns:
        return
    conn.execute(
        f"UPDATE recipe_drafts SET {', '.join(f'{c} = ?' for c in columns)}, "
        f"updated_at = ? WHERE id = ?",
        (*values, utcnow(), draft_id),
    )


def get_draft(conn: sqlite3.Connection, draft_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM recipe_drafts WHERE id = ?", (draft_id,)
    ).fetchone()


def list_drafts(conn: sqlite3.Connection, status: str | None = None) -> list[sqlite3.Row]:
    """Drafts, newest first (list_drafts has no chat surface yet; the DB/API
    surface and its tests are kept)."""
    if status:
        return conn.execute(
            "SELECT * FROM recipe_drafts WHERE status = ? ORDER BY id DESC",
            (status,),
        ).fetchall()
    return conn.execute(
        "SELECT * FROM recipe_drafts ORDER BY id DESC"
    ).fetchall()


# --------------------------------------------------- audit & sync records ---

def record_write(
    conn: sqlite3.Connection,
    *,
    action: str,
    target: str,
    draft_id: int | None = None,
    payload_hash: str | None = None,
    result: str,
    brewfather_id: str | None = None,
) -> int:
    """Append one write-audit row (ToS duty: a record of every write action)."""
    cursor = conn.execute(
        "INSERT INTO write_audit (at, action, target, draft_id, payload_hash, "
        "result, brewfather_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (utcnow(), action, target, draft_id, payload_hash, result, brewfather_id),
    )
    return int(cursor.lastrowid)


def record_sync_run(
    conn: sqlite3.Connection,
    *,
    started_at: str,
    finished_at: str,
    status: str,
    requests: int = 0,
    detail: str | None = None,
) -> int:
    cursor = conn.execute(
        "INSERT INTO sync_runs (started_at, finished_at, status, requests, detail) "
        "VALUES (?, ?, ?, ?, ?)",
        (started_at, finished_at, status, requests, detail),
    )
    return int(cursor.lastrowid)


def set_sync_state(
    conn: sqlite3.Connection,
    resource: str,
    *,
    success: bool,
    item_count: int | None = None,
    last_error: str | None = None,
    at: str | None = None,
) -> None:
    """Update one resource's sync bookkeeping.

    `success=True` stamps `last_success_at` (the TTL reference); a failed
    attempt records `last_error` but keeps the previous success timestamp —
    the last good snapshot stays answerable.
    """
    at = at or utcnow()
    current = get_sync_state(conn, resource)
    last_success = at if success else (current["last_success_at"] if current else None)
    conn.execute(
        "INSERT INTO sync_state (resource, last_success_at, last_attempt_at, "
        "item_count, last_error) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(resource) DO UPDATE SET "
        "last_success_at = excluded.last_success_at, "
        "last_attempt_at = excluded.last_attempt_at, "
        "item_count = excluded.item_count, last_error = excluded.last_error",
        (resource, last_success, at, item_count, last_error),
    )


def get_sync_state(conn: sqlite3.Connection, resource: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM sync_state WHERE resource = ?", (resource,)
    ).fetchone()


def list_sync_state(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM sync_state ORDER BY resource").fetchall()


# ----------------------------------------------------------------- shared ---

def _soft_delete_absent(
    conn: sqlite3.Connection, table: str, keep_ids: list[str], kind: str | None = None
) -> int:
    args: list = [utcnow()]
    sql = f"UPDATE {table} SET deleted_at = ? WHERE deleted_at IS NULL"
    if kind:
        sql += " AND kind = ?"
        args.append(kind)
    if keep_ids:
        marks = ", ".join("?" for _ in keep_ids)
        sql += f" AND id NOT IN ({marks})"
        args.extend(keep_ids)
    cursor = conn.execute(sql, args)
    return cursor.rowcount
