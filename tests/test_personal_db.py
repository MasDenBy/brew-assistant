"""Offline checks for the personal data store (schema + repository).

Covers (PERSONAL_DATA_IMPLEMENTATION_PLAN.md W1):
- schema creation from an empty file, idempotent re-init, WAL mode reported
- upsert recipe: derived ingredient rows rebuilt in-transaction, no duplicates
- soft delete of recipes/inventory absent from a successful pass; queries
  filter soft-deleted rows; failed-sync preservation (no delete call happens
  unless explicitly asked)
- inventory `amount: None` stays None (not tracked is never coerced to 0)
- clear_personal_data: synced tables + aliases + drafts (incl. source text)
  by default; audit kept unless requested; schema recreated usable

Run: .venv\\Scripts\\python.exe tests\\test_personal_db.py
"""
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from personal import db, repository  # noqa: E402

RECIPE = {
    "id": "rec_1",
    "name": "House IPA",
    "style_name": "American IPA",
    "type": "All Grain",
    "batch_size": 19.0,
    "boil_time": 60.0,
    "efficiency": 72.0,
    "og": 1.062,
    "fg": 1.012,
    "abv": 6.5,
    "ibu": 65.0,
    "color": 8.6,
    "updated_at": "2026-11-20T18:12:44Z",
    "raw_json": '{"_id": "rec_1", "name": "House IPA", "equipment": {"name": "Brewzilla"}}',
    "fermentables": [
        {"name": "Pale Ale Malt", "amount_kg": 5.4, "type": "Grain", "color": 3.0, "supplier": "Castle"},
        {"name": "Crystal 40", "amount_kg": 0.35, "type": "Grain", "color": 40.0, "supplier": "Castle"},
    ],
    "hops": [
        {"name": "Cascade", "amount_g": 30.0, "use": "Boil", "time": 60, "time_unit": "min", "alpha": 6.4},
    ],
    "yeasts": [
        {"name": "US-05", "amount": 1, "unit": "pkg", "form": "Dry", "lab": "Fermentis", "attenuation": 81.0},
    ],
    "miscs": [
        {"name": "Irish Moss", "amount": 1, "unit": "tsp", "use": "Boil"},
    ],
}

HOP_ITEMS = [
    {"id": "inv_citra", "name": "Citra (US)", "amount": 425.0, "unit": "g",
     "alpha": 12.0, "supplier": "Yakima Farmer", "type": "Pellet",
     "updated_at": "2026-11-18T20:41:10Z", "raw_json": "{}"},
    {"id": "inv_cascade", "name": "Cascade", "amount": None, "unit": "g",
     "alpha": 6.4, "supplier": None, "type": "Pellet",
     "updated_at": "2026-11-18T20:41:10Z", "raw_json": "{}"},
]


def test_schema_from_empty_and_wal(tmp: Path) -> None:
    path = tmp / "brew.db"
    with db.connect(path, create=True) as conn:
        db.init_db(conn)
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        tables = {
            r["name"] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        draft_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(recipe_drafts)")
        }
        assert "ops_log" in draft_columns
    expected = {
        "meta", "sync_runs", "sync_state", "recipes", "recipe_fermentables",
        "recipe_hops", "recipe_yeasts", "recipe_miscs", "inventory_items",
        "ingredient_aliases", "recipe_drafts", "write_audit",
    }
    assert mode == "wal", mode
    assert expected <= tables, expected - tables
    # no batches/equipment/brewer_preferences tables (out of scope, plan §3.1/3.2)
    forbidden = {"batches", "equipment", "brewer_preferences"}
    assert not (forbidden & tables), forbidden & tables

    # idempotent re-init keeps data and does not raise
    with db.connect(path) as conn:
        db.init_db(conn)
        repository.upsert_recipe(conn, dict(RECIPE))
    with db.connect(path) as conn:
        db.init_db(conn)
        assert conn.execute("SELECT COUNT(*) FROM recipes").fetchone()[0] == 1

    # WAL is persistent on the file: reported on later connections too
    with db.connect(path) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_connect_missing_db_raises(tmp: Path) -> None:
    missing = tmp / "nope" / "brew.db"
    try:
        with db.connect(missing):
            pass
    except FileNotFoundError:
        pass
    else:
        raise AssertionError("connect() created a missing DB without create=True")


def test_upsert_rebuilds_derived_rows(tmp: Path) -> None:
    path = tmp / "brew.db"
    with db.connect(path, create=True) as conn:
        db.init_db(conn)
        repository.upsert_recipe(conn, dict(RECIPE))
        rows = repository.recipe_ingredients(conn, "rec_1")
        assert len(rows["fermentables"]) == 2
        assert len(rows["hops"]) == 1
        assert len(rows["yeasts"]) == 1
        assert len(rows["miscs"]) == 1
        assert rows["fermentables"][0]["position"] == 0
        assert rows["fermentables"][0]["name"] == "Pale Ale Malt"

        # same recipe, fewer/different ingredients -> rebuilt, never duplicated
        updated = dict(RECIPE, name="House IPA v2",
                       raw_json='{"_id": "rec_1", "name": "House IPA v2"}')
        updated["fermentables"] = [{"name": "Maris Otter", "amount_kg": 5.0}]
        updated["hops"] = []
        repository.upsert_recipe(conn, updated)

        assert conn.execute("SELECT COUNT(*) FROM recipes").fetchone()[0] == 1
        rows = repository.recipe_ingredients(conn, "rec_1")
        assert [r["name"] for r in rows["fermentables"]] == ["Maris Otter"]
        assert rows["hops"] == []
        recipe = repository.get_recipe(conn, "rec_1")
        assert recipe["name"] == "House IPA v2"
        assert recipe["raw_json"].startswith('{"_id": "rec_1"')  # replaced wholesale
        assert recipe["synced_at"] is not None


def test_soft_delete_and_query_filtering(tmp: Path) -> None:
    path = tmp / "brew.db"
    with db.connect(path, create=True) as conn:
        db.init_db(conn)
        repository.upsert_recipe(conn, dict(RECIPE))          # rec_1
        second = dict(RECIPE, id="rec_2", name="Dark Stout")
        repository.upsert_recipe(conn, second)
        repository.upsert_inventory_items(conn, "hops", HOP_ITEMS)
        repository.upsert_inventory_items(
            conn, "yeasts",
            [{"id": "inv_us05", "name": "US-05", "amount": 2, "unit": "pkg",
              "alpha": None, "supplier": "Fermentis", "type": "Dry",
              "updated_at": None, "raw_json": "{}"}],
        )

        # successful full pass saw only rec_1 + Citra -> others soft-deleted
        assert repository.soft_delete_absent_recipes(conn, ["rec_1"]) == 1
        assert repository.soft_delete_absent_inventory(conn, "hops", ["inv_citra"]) == 1

        assert repository.get_recipe(conn, "rec_2") is None
        assert [r["id"] for r in repository.recent_recipes(conn)] == ["rec_1"]
        assert [r["name"] for r in repository.list_inventory(conn, "hops")] == ["Citra (US)"]
        assert repository.inventory_counts(conn) == {"hops": 1, "yeasts": 1}

        # soft delete only marks; the physical row and derived rows remain
        assert conn.execute("SELECT COUNT(*) FROM recipes").fetchone()[0] == 2
        assert conn.execute(
            "SELECT deleted_at FROM recipes WHERE id = 'rec_2'"
        ).fetchone()["deleted_at"] is not None
        assert conn.execute("SELECT COUNT(*) FROM recipe_yeasts").fetchone()[0] == 2


def test_failed_sync_preserves_snapshot(tmp: Path) -> None:
    path = tmp / "brew.db"
    with db.connect(path, create=True) as conn:
        db.init_db(conn)
        repository.upsert_inventory_items(conn, "hops", HOP_ITEMS)

        # a failed pass records the error but touches nothing else
        repository.set_sync_state(conn, "inventory.hops", success=False,
                                  last_error="429 after 3 attempts")
        assert sorted(r["id"] for r in repository.list_inventory(conn, "hops")) == [
            "inv_cascade", "inv_citra"]
        state = repository.get_sync_state(conn, "inventory.hops")
        assert state["last_error"] == "429 after 3 attempts"
        assert state["last_success_at"] is None

        # a later successful pass stamps success and soft-deletes absent rows
        repository.upsert_inventory_items(conn, "hops", [HOP_ITEMS[0]])
        repository.soft_delete_absent_inventory(conn, "hops", ["inv_citra"])
        repository.set_sync_state(conn, "inventory.hops", success=True, item_count=1)
        state = repository.get_sync_state(conn, "inventory.hops")
        assert state["last_success_at"] is not None
        assert state["item_count"] == 1


def test_untracked_inventory_stays_none(tmp: Path) -> None:
    path = tmp / "brew.db"
    with db.connect(path, create=True) as conn:
        db.init_db(conn)
        repository.upsert_inventory_items(conn, "hops", HOP_ITEMS)
        cascade = next(r for r in repository.list_inventory(conn, "hops")
                       if r["name"] == "Cascade")
        assert cascade["amount"] is None  # never 0: "not tracked", plan §4.2


def test_aliases(tmp: Path) -> None:
    path = tmp / "brew.db"
    with db.connect(path, create=True) as conn:
        db.init_db(conn)
        repository.add_alias(conn, "hops", "citra", "citra us", source="confirmed")
        repository.add_alias(conn, "hops", "citra", "citra pellet t90", source="manual")
        alias = repository.get_alias(conn, "hops", "citra")
        assert alias["canonical_norm"] == "citra pellet t90"  # re-confirm replaces
        assert alias["source"] == "manual"
        assert len(repository.list_aliases(conn)) == 1
        assert repository.get_alias(conn, "fermentables", "citra") is None  # kind isolated


def test_drafts_and_write_audit(tmp: Path) -> None:
    path = tmp / "brew.db"
    with db.connect(path, create=True) as conn:
        db.init_db(conn)
        spec = {"name": None, "batch_size": 19, "fermentables": [{"name": "Pale"}]}
        draft_id = repository.create_draft(
            conn, source_kind="paste", source_ref=None,
            source_text="19 L batch...", spec=spec,
        )
        ops = [{"at": "t1", "op": "set_header", "change": "changed name"}]
        repository.update_draft(
            conn, draft_id, status="validated", spec=spec, ops_log=ops)
        draft = repository.get_draft(conn, draft_id)
        assert draft["status"] == "validated"
        assert draft["spec_json"] and '"batch_size": 19' in draft["spec_json"]
        assert draft["source_text"] == "19 L batch..."
        assert json.loads(draft["ops_log"]) == ops

        repository.update_draft(
            conn, draft_id, brewfather_id="bf_new_1", status="created")
        assert repository.get_draft(conn, draft_id)["brewfather_id"] == "bf_new_1"

        repository.record_write(
            conn, action="create_recipe", target="brewfather",
            draft_id=draft_id, payload_hash="abc123", result="created",
            brewfather_id="bf_new_1",
        )
        audits = conn.execute("SELECT * FROM write_audit").fetchall()
        assert len(audits) == 1
        assert audits[0]["payload_hash"] == "abc123"  # hash only, never payload

        try:
            repository.update_draft(conn, draft_id, nonsense="x")
        except ValueError:
            pass
        else:
            raise AssertionError("unknown draft fields must be rejected")


def test_legacy_draft_ops_log_migration(tmp: Path) -> None:
    path = tmp / "legacy.db"
    with db.connect(path, create=True) as conn:
        conn.executescript("""
            CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
            INSERT INTO meta VALUES('schema_version', '1');
            CREATE TABLE recipe_drafts(
              id INTEGER PRIMARY KEY, created_at TEXT, updated_at TEXT,
              status TEXT, source_kind TEXT, source_ref TEXT, source_text TEXT,
              spec_json TEXT NOT NULL, validation_json TEXT,
              brewfather_id TEXT, error TEXT
            );
            INSERT INTO recipe_drafts(
              created_at, updated_at, status, source_kind, source_text, spec_json
            ) VALUES('t0', 't0', 'draft', 'paste', 'private source', '{"name":"Legacy"}');
        """)
        db.init_db(conn)
        columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(recipe_drafts)")
        }
        assert "ops_log" in columns
        legacy = repository.get_draft(conn, 1)
        assert legacy["source_text"] == "private source"
        assert json.loads(legacy["spec_json"]) == {"name": "Legacy"}
        assert legacy["ops_log"] is None
        assert conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone()[0] == db.SCHEMA_VERSION
        ops = [{"at": "t1", "op": "remove_line", "kind": "hops"}]
        repository.update_draft(conn, 1, ops_log=ops)
        # Re-running the upgrade is harmless and preserves the new log.
        db.init_db(conn)
        assert json.loads(repository.get_draft(conn, 1)["ops_log"]) == ops


def test_legacy_inventory_origin_lab_migration(tmp: Path) -> None:
    """A pre-v3 inventory table gains origin/lab columns; data is preserved."""
    path = tmp / "legacy_inv.db"
    with db.connect(path, create=True) as conn:
        conn.executescript("""
            CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
            INSERT INTO meta VALUES('schema_version', '2');
            CREATE TABLE inventory_items(
              id TEXT PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL,
              amount REAL, unit TEXT, alpha REAL, supplier TEXT, type TEXT,
              updated_at TEXT, raw_json TEXT, deleted_at TEXT
            );
            INSERT INTO inventory_items(
              id, kind, name, amount, unit, supplier, raw_json
            ) VALUES('i1', 'fermentables', 'Pilsner', 5.0, 'kg', 'BEST', '{}');
        """)
        db.init_db(conn)
        columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(inventory_items)")
        }
        assert {"origin", "lab"} <= columns
        row = conn.execute(
            "SELECT * FROM inventory_items WHERE id = 'i1'").fetchone()
        assert row["name"] == "Pilsner" and row["supplier"] == "BEST"
        assert row["origin"] is None and row["lab"] is None


def test_clear_personal_data(tmp: Path) -> None:
    path = tmp / "brew.db"
    with db.connect(path, create=True) as conn:
        db.init_db(conn)
        repository.upsert_recipe(conn, dict(RECIPE))
        repository.upsert_inventory_items(conn, "hops", HOP_ITEMS)
        repository.add_alias(conn, "hops", "citra", "citra us")
        draft_id = repository.create_draft(
            conn, source_kind="paste", source_ref=None, source_text="secret notes",
            spec={"name": "x"})
        repository.record_write(conn, action="create_recipe", target="brewfather",
                                draft_id=draft_id, payload_hash="abc", result="created")
        repository.record_sync_run(conn, started_at="t0", finished_at="t1",
                                   status="ok", requests=8)

    # default: synced tables + aliases + drafts go; the hash-only audit stays
    db.clear_personal_data(path)
    with db.connect(path) as conn:
        for table in ("recipes", "inventory_items", "ingredient_aliases",
                      "recipe_drafts", "sync_runs", "sync_state"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM write_audit").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM recipe_yeasts").fetchone()[0] == 0
        assert conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0] == db.SCHEMA_VERSION

    # drafts can be kept, and the audit can be cleared explicitly
    with db.connect(path) as conn:
        db.init_db(conn)
        repository.create_draft(conn, source_kind="paste", source_ref=None,
                                source_text="notes", spec={})
    db.clear_personal_data(path, include_drafts=False)
    with db.connect(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM recipe_drafts").fetchone()[0] == 1
    db.clear_personal_data(path, include_audit=True)
    with db.connect(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM write_audit").fetchone()[0] == 0
        # still usable afterwards
        repository.upsert_recipe(conn, dict(RECIPE))
        assert repository.get_recipe(conn, "rec_1") is not None


def test_queries_by_name(tmp: Path) -> None:
    path = tmp / "brew.db"
    with db.connect(path, create=True) as conn:
        db.init_db(conn)
        repository.upsert_recipe(conn, dict(RECIPE))
        repository.upsert_recipe(conn, dict(RECIPE, id="rec_3", name="House Amber"))
        repository.upsert_recipe(conn, dict(RECIPE, id="rec_4", name="Session Sour"))
        assert [r["id"] for r in repository.find_recipes(conn, "house ipa")] == ["rec_1"]
        assert [r["id"] for r in repository.find_recipes(conn, "house")] in (
            ["rec_1", "rec_3"], ["rec_3", "rec_1"])  # tie order by updated_at/id
        assert repository.find_recipes(conn, "") == []  # no tokens -> no results
        assert [r["id"] for r in repository.find_recipes(conn, "session")] == ["rec_4"]


def main() -> None:
    tests = [
        (test_schema_from_empty_and_wal,
         "schema from empty, idempotent re-init, WAL reported, no out-of-scope tables"),
        (test_connect_missing_db_raises,
         "connect() refuses to create a missing DB without create=True"),
        (test_upsert_rebuilds_derived_rows,
         "recipe upsert rebuilds derived rows in-transaction (no duplicates)"),
        (test_soft_delete_and_query_filtering,
         "soft delete marks rows; queries filter deleted; physical rows remain"),
        (test_failed_sync_preserves_snapshot,
         "failed sync preserves the last good snapshot and records last_error"),
        (test_untracked_inventory_stays_none,
         "inventory amount None stays None (never coerced to 0)"),
        (test_aliases,
         "aliases stored per kind, re-confirm replaces, kind isolation"),
        (test_drafts_and_write_audit,
         "drafts store spec/source/ops-log; write audit keeps hash only"),
        (test_legacy_draft_ops_log_migration,
         "legacy drafts gain ops_log idempotently without losing source/spec data"),
        (test_legacy_inventory_origin_lab_migration,
         "legacy inventory gains origin/lab columns idempotently, data preserved"),
        (test_clear_personal_data,
         "clear-data drops synced/aliases/drafts, keeps audit by default, still usable"),
        (test_queries_by_name,
         "recipe queries by name tokens, empty query returns nothing"),
    ]
    for fn, label in tests:
        with tempfile.TemporaryDirectory() as tmp_name:
            fn(Path(tmp_name))
        print(f"PASS: {label}")


if __name__ == "__main__":
    main()
