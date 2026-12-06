"""SQLite store for the brewer's personal data (synced Brewfather cache,
local recipe drafts, write audit).

Design (PERSONAL_DATA_PLAN.md §6):
- one short-lived connection per operation — no module-level handle, so a
  sync subprocess and the Streamlit UI never hold stale handles;
- WAL mode + `busy_timeout` so concurrent readers rarely block;
- soft deletes (`deleted_at`) keep sync history; every query filters them;
- `clear_personal_data()` drops the synced tables, learned aliases, and
  local drafts (with their source text); the hash-only write audit is kept
  unless the caller opts in. Credentials are environment-owned and are
  never touched by this module.

Batches and equipment are deliberately out of scope (plan §18): no tables,
no columns, nothing to migrate later.
"""
from __future__ import annotations

import contextlib
import sqlite3
from pathlib import Path

from config import load_config

SCHEMA_VERSION = "3"

# `user_data/` is gitignored (plan §14); the path itself is resolved by
# config.py like every other path in config.yaml.
DEFAULT_DB = "user_data/brew.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(
  key TEXT PRIMARY KEY,
  value TEXT
);

CREATE TABLE IF NOT EXISTS sync_runs(
  id INTEGER PRIMARY KEY,
  started_at TEXT,
  finished_at TEXT,
  status TEXT,                                    -- ok | partial | failed
  requests INTEGER,
  detail TEXT
);

CREATE TABLE IF NOT EXISTS sync_state(
  resource TEXT PRIMARY KEY,                      -- recipes | inventory.hops | ...
  last_success_at TEXT,
  last_attempt_at TEXT,
  item_count INTEGER,
  last_error TEXT
);

CREATE TABLE IF NOT EXISTS recipes(
  id TEXT PRIMARY KEY,                            -- Brewfather _id
  name TEXT NOT NULL,
  style_name TEXT,
  type TEXT,
  batch_size REAL,
  boil_time REAL,
  efficiency REAL,
  og REAL,
  fg REAL,
  abv REAL,
  ibu REAL,
  color REAL,
  updated_at TEXT,
  raw_json TEXT NOT NULL,
  synced_at TEXT NOT NULL,
  deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS recipe_fermentables(
  recipe_id TEXT NOT NULL REFERENCES recipes(id) ON DELETE CASCADE,
  position INTEGER NOT NULL,
  name TEXT,
  amount_kg REAL,
  type TEXT,
  color REAL,
  supplier TEXT,
  PRIMARY KEY (recipe_id, position)
);

CREATE TABLE IF NOT EXISTS recipe_hops(
  recipe_id TEXT NOT NULL REFERENCES recipes(id) ON DELETE CASCADE,
  position INTEGER NOT NULL,
  name TEXT,
  amount_g REAL,
  use TEXT,
  time REAL,
  time_unit TEXT,
  alpha REAL,
  PRIMARY KEY (recipe_id, position)
);

CREATE TABLE IF NOT EXISTS recipe_yeasts(
  recipe_id TEXT NOT NULL REFERENCES recipes(id) ON DELETE CASCADE,
  position INTEGER NOT NULL,
  name TEXT,
  amount REAL,
  unit TEXT,
  form TEXT,
  lab TEXT,
  attenuation REAL,
  PRIMARY KEY (recipe_id, position)
);

CREATE TABLE IF NOT EXISTS recipe_miscs(
  recipe_id TEXT NOT NULL REFERENCES recipes(id) ON DELETE CASCADE,
  position INTEGER NOT NULL,
  name TEXT,
  amount REAL,
  unit TEXT,
  use TEXT,
  PRIMARY KEY (recipe_id, position)
);

CREATE TABLE IF NOT EXISTS inventory_items(
  id TEXT PRIMARY KEY,                            -- Brewfather _id
  kind TEXT NOT NULL,                             -- hops | fermentables | yeasts | miscs
  name TEXT NOT NULL,
  amount REAL,                                    -- stock amount; NULL = not tracked, never 0
  unit TEXT,
  alpha REAL,
  supplier TEXT,
  origin TEXT,
  lab TEXT,
  type TEXT,
  updated_at TEXT,
  raw_json TEXT,
  deleted_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_inventory_kind ON inventory_items(kind, deleted_at);

CREATE TABLE IF NOT EXISTS ingredient_aliases(
  kind TEXT NOT NULL,
  alias_norm TEXT NOT NULL,
  canonical_norm TEXT NOT NULL,
  source TEXT,                                    -- manual | confirmed
  PRIMARY KEY (kind, alias_norm)
);

CREATE TABLE IF NOT EXISTS recipe_drafts(
  id INTEGER PRIMARY KEY,
  created_at TEXT,
  updated_at TEXT,
  status TEXT,                                    -- draft | validated | created | failed
  source_kind TEXT,
  source_ref TEXT,
  source_text TEXT,
  spec_json TEXT NOT NULL,
  validation_json TEXT,
  ops_log TEXT,                                     -- JSON list of validated chat edits
  brewfather_id TEXT,
  error TEXT
);

CREATE TABLE IF NOT EXISTS write_audit(
  id INTEGER PRIMARY KEY,
  at TEXT,
  action TEXT,
  target TEXT,
  draft_id INTEGER,
  payload_hash TEXT,                              -- hash only; never the payload
  result TEXT,
  brewfather_id TEXT
);
"""

# Dropped (and recreated empty) by clear_personal_data(). recipe_drafts and
# write_audit are conditional on the caller's opt-in flags.
_SYNCED_TABLES = (
    "recipe_fermentables",
    "recipe_hops",
    "recipe_yeasts",
    "recipe_miscs",
    "recipes",
    "inventory_items",
    "sync_state",
    "sync_runs",
)


def resolve_db_path(db_path: str | Path | None = None) -> Path:
    """Explicit argument wins; otherwise the config-resolved `user_db` path."""
    if db_path is not None:
        return Path(db_path)
    return Path(load_config()["user_db"])


@contextlib.contextmanager
def connect(db_path: str | Path | None = None, create: bool = False):
    """Open a short-lived connection; commit on success, rollback on error.

    `create=True` also makes the parent directory (first run / tests). Without
    it a missing DB file raises FileNotFoundError — the chat path must detect
    "no local DB" and fall back, never silently create one.
    """
    path = resolve_db_path(db_path)
    if not create and not path.exists():
        raise FileNotFoundError(f"personal DB not found: {path}")
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(conn: sqlite3.Connection) -> None:
    """Create/upgrade the schema idempotently and stamp its current version."""
    conn.executescript(_SCHEMA)
    # CREATE TABLE IF NOT EXISTS does not add columns to an existing table.
    # Keep these additive migrations here so every setup/import/edit entry
    # point can upgrade an older database without losing its data.
    draft_columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(recipe_drafts)")
    }
    if "ops_log" not in draft_columns:
        conn.execute("ALTER TABLE recipe_drafts ADD COLUMN ops_log TEXT")
    inventory_columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(inventory_items)")
    }
    # Brewer context (supplier/lab/origin) added with schema v3; existing rows
    # pick the values up on the next Brewfather sync.
    for column in ("origin", "lab"):
        if column not in inventory_columns:
            conn.execute(f"ALTER TABLE inventory_items ADD COLUMN {column} TEXT")
    conn.execute(
        "INSERT INTO meta(key, value) VALUES('schema_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (SCHEMA_VERSION,),
    )


def init_db_file(db_path: str | Path | None = None) -> Path:
    """Convenience for setup paths: create the DB file and return its path."""
    path = resolve_db_path(db_path)
    with connect(path, create=True) as conn:
        init_db(conn)
    return path


def clear_personal_data(
    db_path: str | Path | None = None,
    include_drafts: bool = True,
    include_audit: bool = False,
) -> None:
    """Drop synced tables, learned aliases, and (by default) local drafts.

    ToS deletion duty + user control (plan §3.6, §18 decision 9):
    - synced data tables, sync state/runs, and aliases always go;
    - drafts including their source text go unless `include_drafts=False`;
    - the hash-only write audit is kept unless `include_audit=True`;
    - credentials are environment-owned and untouched.
    Tables are recreated empty and the file is VACUUMed so the removed data
    is actually freed, not just unlinked.
    """
    tables = list(_SYNCED_TABLES) + ["ingredient_aliases"]
    if include_drafts:
        tables.append("recipe_drafts")
    if include_audit:
        tables.append("write_audit")
    with connect(db_path, create=True) as conn:
        for table in tables:
            conn.execute(f"DROP TABLE IF EXISTS {table}")
        init_db(conn)
    with connect(db_path) as conn:
        conn.isolation_level = None  # VACUUM cannot run inside a transaction
        conn.execute("VACUUM")
