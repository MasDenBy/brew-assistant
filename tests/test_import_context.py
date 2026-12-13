"""Offline tests for fresh conversational-import context and gating.

Run: .venv\\Scripts\\python.exe tests\test_import_context.py
"""
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from personal import db, draft_ops, import_context, repository  # noqa: E402

CFG = {
    "integrations": {"brewfather": {"enabled": True, "sync": {"warn_after_minutes": 1440}}},
    "agent": {"import_context_max_chars": 6000},
}


def spec() -> dict:
    return {
        "name": "Chat [2] IPA", "style": "American IPA", "type": "All Grain",
        "batch_size_l": 19.0, "boil_time_min": 60.0, "efficiency_pct": 72.0,
        "og": 1.06, "fg": 1.012,
        "fermentables": [{"name": "Pale Ale", "amount": 5.0, "unit": "kg", "use": "Mash"}],
        "hops": [{"name": "Cascade", "amount": 50.0, "unit": "g", "use": "Boil",
                  "time": 60.0, "time_unit": "min"}],
        "yeasts": [{"name": "US-05", "amount": 1.0, "unit": "pkg"}],
        "miscs": [],
        "mash": {"temp_c": 66.0, "duration_min": 60.0},
        "boil": {"duration_min": 60.0}, "process_notes": [],
        "missing_fields": [],
    }


def seed(path: Path, with_inventory: bool = True) -> int:
    with db.connect(path, create=True) as conn:
        db.init_db(conn)
        draft_id = repository.create_draft(
            conn, source_kind="paste", source_ref=None, source_text="source", spec=spec(),
        )
        if with_inventory:
            repository.upsert_inventory_items(conn, "fermentables", [{
                "id": "f1", "name": "Pale Ale", "amount": 3.0, "unit": "kg",
                "alpha": None, "supplier": None, "type": None,
                "updated_at": None, "raw_json": "{}",
            }])
            repository.upsert_inventory_items(conn, "hops", [{
                "id": "h1", "name": "Cascade", "amount": 100.0, "unit": "g",
                "alpha": 6.0, "supplier": None, "type": "Pellet",
                "updated_at": None, "raw_json": "{}",
            }])
            repository.upsert_inventory_items(conn, "yeasts", [{
                "id": "y1", "name": "US-05", "amount": 2.0, "unit": "pkg",
                "alpha": None, "supplier": "Fermentis", "type": "Dry",
                "updated_at": None, "raw_json": "{}",
            }])
            repository.set_sync_state(conn, "inventory.hops", success=True, item_count=1)
        return draft_id


def test_spec_plan_coverage_inventory_and_records(tmp: Path) -> None:
    path = tmp / "brew.db"
    draft_id = seed(path)
    with db.connect(path) as conn:
        ctx = import_context.build(CFG, conn, draft_id)
    assert ctx.intent == "import"
    assert ctx.text.startswith("<user_data>") and ctx.text.rstrip().endswith("</user_data>")
    assert "Chat (2) IPA" in ctx.text and "Chat [2] IPA" not in ctx.text
    assert "Pale Ale" in ctx.text and "5 kg" in ctx.text
    assert "deterministic process plan" in ctx.text and "1. Prepare" in ctx.text
    assert "Pale Ale: SHORT (needs 5 kg, you have 3 kg, 2 kg missing)" in ctx.text
    assert "Cascade: covered (100 g on hand)" in ctx.text
    assert "inventory (from your Brewfather sync)" in ctx.text
    assert ctx.caption and "your Brewfather data" in ctx.caption
    assert ctx.records[0]["kind"] == "recipe_draft" and ctx.records[0]["id"] == draft_id
    assert {record["id"] for record in ctx.records[1:]} == {"f1", "h1", "y1"}


def test_coverage_recomputed_after_edit(tmp: Path) -> None:
    path = tmp / "brew.db"
    draft_id = seed(path)
    with db.connect(path) as conn:
        before = import_context.build(CFG, conn, draft_id)
        assert "2 kg missing" in before.text
        updated, error = draft_ops.apply(json.loads(repository.get_draft(conn, draft_id)["spec_json"]), {
            "op": "update_line", "kind": "fermentables", "name": "Pale Ale",
            "field": "amount", "value": "3 kg",
        })
        assert error is None
        repository.update_draft(conn, draft_id, spec=updated)
        after = import_context.build(CFG, conn, draft_id)
    assert "Pale Ale: covered (3 kg on hand)" in after.text
    assert "2 kg missing" not in after.text


def test_no_inventory_and_disabled_text(tmp: Path) -> None:
    path = tmp / "empty.db"
    draft_id = seed(path, with_inventory=False)
    with db.connect(path) as conn:
        active, notice = import_context.import_mode_active(CFG, conn)
        assert active and notice == "no inventory synced — coverage not available"
        ctx = import_context.build(CFG, conn, draft_id)
        assert notice in ctx.text
        assert "inventory (from your Brewfather sync)" not in ctx.text
        assert len(ctx.records) == 1
        disabled = {"integrations": {"brewfather": {"enabled": False}}}
        active, disabled_notice = import_context.import_mode_active(disabled, conn)
        assert not active and "disabled" in disabled_notice
        disabled_ctx = import_context.build(disabled, conn, draft_id)
        assert "no inventory connected — coverage not available" in disabled_ctx.text
        assert "inventory (from your Brewfather sync)" not in disabled_ctx.text
        assert len(disabled_ctx.records) == 1


def test_aliases_feed_coverage(tmp: Path) -> None:
    path = tmp / "alias.db"
    draft_id = seed(path, with_inventory=False)
    with db.connect(path) as conn:
        row = repository.get_draft(conn, draft_id)
        changed = json.loads(row["spec_json"])
        changed["hops"] = [{"name": "Citra Pellet T90", "amount": 50.0, "unit": "g"}]
        repository.update_draft(conn, draft_id, spec=changed)
        repository.upsert_inventory_items(conn, "hops", [{
            "id": "h1", "name": "Citra (US)", "amount": 25.0, "unit": "g",
            "alpha": 12.0, "supplier": None, "type": "Pellet",
            "updated_at": None, "raw_json": "{}",
        }])
        repository.add_alias(conn, "hops", "citra t90", "citra us", source="confirmed")
        ctx = import_context.build(CFG, conn, draft_id)
    assert "Citra Pellet T90: SHORT (needs 50 g, you have 25 g, 25 g missing)" in ctx.text
    assert "Citra Pellet T90: not tracked" not in ctx.text


def test_inventory_tail_truncated_not_draft(tmp: Path) -> None:
    path = tmp / "large.db"
    draft_id = seed(path)
    with db.connect(path) as conn:
        for index in range(30):
            repository.upsert_inventory_items(conn, "miscs", [{
                "id": f"m{index}", "name": f"A very long miscellaneous ingredient name {index}",
                "amount": float(index + 1), "unit": "items", "alpha": None,
                "supplier": None, "type": "Long type description",
                "updated_at": "2026-01-01T00:00:00Z", "raw_json": "{}",
            }])
        full = import_context.build(CFG, conn, draft_id).text
        fixed = full.split("\n\ninventory (from", 1)[0].removeprefix("<user_data>\n")
        cfg = {"integrations": CFG["integrations"],
               "agent": {"import_context_max_chars": len(fixed) + 140}}
        capped = import_context.build(cfg, conn, draft_id)
    assert len(capped.text) <= len(fixed) + 140, (len(capped.text), len(fixed) + 140)
    assert fixed in capped.text  # complete draft + plan + coverage survives
    assert "(truncated)" in capped.text
    assert capped.text.rstrip().endswith("</user_data>")


def test_oversized_fixed_draft_is_preserved(tmp: Path) -> None:
    path = tmp / "oversize.db"
    draft_id = seed(path)
    cfg = {"integrations": CFG["integrations"], "agent": {"import_context_max_chars": 100}}
    with db.connect(path) as conn:
        ctx = import_context.build(cfg, conn, draft_id)
    assert len(ctx.text) > 100
    assert "Chat (2) IPA" in ctx.text and "deterministic process plan" in ctx.text
    assert "inventory omitted" in ctx.text
    assert ctx.text.rstrip().endswith("</user_data>")


def test_style_pin_candidates_priority_and_windows(tmp: Path) -> None:
    # detected style first, verbatim
    assert import_context.style_pin_candidates({"style": "American Lager"}) == [
        "American Lager",
    ]
    # no style field: trailing windows of the name, longest first, brand
    # words dropped by failing the full name ("Just Lite American Lager")
    assert import_context.style_pin_candidates(
        {"name": "Just Lite American Lager"}
    ) == ["Just Lite American Lager", "Lite American Lager", "American Lager"]
    # style field wins over the name windows, which remain fallbacks for
    # when the style field matches no guideline title
    assert import_context.style_pin_candidates(
        {"style": "Light American Lager", "name": "Just Lite American Lager"}
    ) == ["Light American Lager", "Just Lite American Lager",
          "Lite American Lager", "American Lager"]
    # names longer than 4 words cap at the last 4
    long = import_context.style_pin_candidates(
        {"name": "Big Brewing Co Old Time American Lager"}
    )
    assert long == ["Old Time American Lager", "Time American Lager",
                    "American Lager"]
    # nothing to match on -> no pin candidates (never a guess)
    assert import_context.style_pin_candidates({}) == []
    assert import_context.style_pin_candidates(None) == []


def main() -> None:
    tests = [
        test_spec_plan_coverage_inventory_and_records,
        test_coverage_recomputed_after_edit,
        test_no_inventory_and_disabled_text,
        test_aliases_feed_coverage,
        test_inventory_tail_truncated_not_draft,
        test_oversized_fixed_draft_is_preserved,
        test_style_pin_candidates_priority_and_windows,
    ]
    for test in tests:
        with tempfile.TemporaryDirectory() as tmp:
            test(Path(tmp))
        print(f"PASS: {test.__name__}")
    print(f"ALL {len(tests)} PASSED")


if __name__ == "__main__":
    main()
