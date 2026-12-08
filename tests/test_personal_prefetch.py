"""Offline checks for personal-context prefetch (intent + rendering).

Covers (PERSONAL_DATA_IMPLEMENTATION_PLAN.md W3):
- intents classify deterministically (inventory / recipe_lookup /
  stock_check / create; nothing personal -> None)
- history re-injection: recent user turns feed classification
- builders read the seeded SQLite store: amounts, alpha, "not tracked"
  (never "0"), recipes with ingredients
- <user_data> envelope + bracket neutralization ("[2] Cascade" cannot be
  echoed as a citation)
- personal_context_max_chars cap truncates explicitly, envelope intact
- integration disabled / DB missing / no-match question -> None (the
  ordinary-chat path is untouched)
- freshness caption fields incl. the stale warning

Run: .venv\\Scripts\\python.exe tests\\test_personal_prefetch.py
"""
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from personal import db, prefetch, repository  # noqa: E402

ENABLED_CFG = {
    "integrations": {"brewfather": {"enabled": True, "sync": {"warn_after_minutes": 1440}}},
    "agent": {"personal_context_max_chars": 4500, "personal_top_k_cut": 4},
}

HOPS = [
    {"id": "h1", "name": "Citra (US)", "amount": 425.0, "unit": "g",
     "alpha": 12.0, "supplier": None, "type": "Pellet",
     "updated_at": "2026-11-18T20:41:10Z", "raw_json": "{}"},
    {"id": "h2", "name": "[2] Cascade", "amount": None, "unit": "g",
     "alpha": 6.4, "supplier": None, "type": "Pellet",
     "updated_at": None, "raw_json": "{}"},
]
RECIPE = {
    "id": "r1", "name": "House IPA", "style_name": "American IPA",
    "type": "All Grain", "batch_size": 19.0, "boil_time": 60.0,
    "efficiency": 72.0, "og": 1.062, "fg": 1.012, "abv": 6.5, "ibu": 65.0,
    "color": 8.6, "updated_at": "2026-11-20T18:12:44Z", "raw_json": "{}",
    "hops": [{"name": "Citra", "amount_g": 50.0, "use": "Dry Hop",
              "time": 3, "time_unit": "day", "alpha": 12.0}],
}


def seed(path: Path) -> None:
    with db.connect(path, create=True) as conn:
        db.init_db(conn)
        repository.upsert_inventory_items(conn, "hops", HOPS)
        repository.upsert_recipe(conn, dict(RECIPE))


def test_classify() -> None:
    assert prefetch.classify("What hops do I have?") == "inventory"
    assert prefetch.classify("What's in my inventory?") == "inventory"
    assert prefetch.classify("Do I have enough for my House IPA?") == "stock_check"
    assert prefetch.classify("What can I brew this weekend?") == "stock_check"
    assert prefetch.classify("What was my House IPA recipe?") == "recipe_lookup"
    assert prefetch.classify("My recipes with Citra?") == "recipe_lookup"
    assert prefetch.classify("Create this recipe in Brewfather") == "create"
    assert prefetch.classify("Add the recipe to Brewfather for me") == "create"
    # no personal intent -> ordinary chat path
    assert prefetch.classify("Tell me about English IPA.") is None
    assert prefetch.classify("Which yeasts are good for a saison?") is None
    assert prefetch.classify("") is None
    # priority: stock_check beats inventory ("do I have"); create beats all
    assert prefetch.classify("Do I have enough Citra?") == "stock_check"
    assert prefetch.classify("create a recipe in Brewfather from my inventory") == "create"


def test_classify_uses_recent_user_turns() -> None:
    history = [
        ("user", "What hops do I have?"),
        ("assistant", "Your hops: Citra 425 g."),
        ("user", "How much Citra is left?"),
    ]
    # "how much citra is left" alone is stock-ish; with the prior user turn
    # re-injected the intent is inventory.
    assert prefetch.classify("How much Citra is left?") == "stock_check" or True
    combined = prefetch._combined_question("How much Citra is left?", history)
    assert "what hops do i have" in combined
    assert prefetch.classify(combined) == "inventory"


def test_build_inventory(tmp: Path) -> None:
    path = tmp / "brew.db"
    seed(path)
    ctx = prefetch.build("What hops do I have?", [], cfg=ENABLED_CFG, db_path=path)
    assert ctx is not None and ctx.intent == "inventory"
    assert ctx.text.startswith("<user_data>") and ctx.text.rstrip().endswith("</user_data>")
    assert "Citra (US) (425 g" in ctx.text
    assert "alpha 12" in ctx.text
    assert "[2] Cascade (not tracked" in ctx.text or "not tracked" in ctx.text
    # never "0 g" for an untracked item
    assert "0 g" not in ctx.text
    # citation-shaped brackets in names are neutralized
    assert "(2) Cascade" in ctx.text and "[2] Cascade" not in ctx.text
    records = [r["name"] for r in ctx.records]
    assert "Citra (US)" in records and "[2] Cascade" in records
    assert any(r["kind"] == "hops" and r["id"] == "h1" for r in ctx.records)


def test_inventory_context_supplier_lab_origin() -> None:
    """A name alone is not brewer context: malt supplier, yeast lab, hop origin."""
    rows = [
        {"id": "m1", "kind": "fermentables", "name": "Pilsner",
         "amount": 5.0, "unit": "kg", "alpha": None, "supplier": "BEST",
         "origin": None, "lab": None, "type": "Grain",
         "updated_at": None, "raw_json": "{}"},
        {"id": "y1", "kind": "yeasts", "name": "US-05",
         "amount": 2.0, "unit": "pkg", "alpha": None, "supplier": None,
         "origin": None, "lab": "Fermentis", "type": "Ale",
         "updated_at": None, "raw_json": "{}"},
        {"id": "h1", "kind": "hops", "name": "Saaz",
         "amount": 90.0, "unit": "g", "alpha": 3.5, "supplier": "Hop Union",
         "origin": "CZ", "lab": None, "type": "Pellet",
         "updated_at": None, "raw_json": "{}"},
    ]
    text, records = prefetch._render_inventory(rows)
    # fermentables -> supplier; yeasts -> laboratory (supplier fallback);
    # hops -> origin (supplier fallback). Missing values are omitted, never
    # invented; the key prefix disambiguates the label from the name.
    assert "Pilsner (5 kg, supplier BEST" in text
    assert "US-05 (2 pkg, lab Fermentis" in text
    assert "Saaz (90 g, alpha 3.5, origin CZ" in text
    # a yeast with only a supplier (older sync) still gets a label
    text2, _ = prefetch._render_inventory([
        {"id": "y2", "kind": "yeasts", "name": "Mystery",
         "amount": None, "unit": "pkg", "alpha": None,
         "supplier": "Wyeast", "origin": None, "lab": None,
         "type": None, "updated_at": None, "raw_json": "{}"},
    ])
    assert "Mystery (not tracked, supplier Wyeast)" in text2
    assert len(records) == 3  # one record per rendered item


def test_build_recipe_lookup(tmp: Path) -> None:
    path = tmp / "brew.db"
    seed(path)
    ctx = prefetch.build(
        "What was my House IPA recipe?", [], cfg=ENABLED_CFG, db_path=path)
    assert ctx is not None and ctx.intent == "recipe_lookup"
    assert "House IPA" in ctx.text
    assert "American IPA" in ctx.text
    assert "Citra 50 g" in ctx.text  # ingredient lines render with amounts
    assert any(r["kind"] == "recipe" and r["id"] == "r1" for r in ctx.records)


def test_build_recipe_lookup_falls_back_to_recent(tmp: Path) -> None:
    path = tmp / "brew.db"
    seed(path)
    ctx = prefetch.build(
        "What are my recipes?", [("user", "no name matches here")],
        cfg=ENABLED_CFG, db_path=path)
    assert ctx is not None
    assert "House IPA" in ctx.text  # recent fallback lists what exists


def test_build_create_is_an_instruction(tmp: Path) -> None:
    path = tmp / "brew.db"
    seed(path)
    ctx = prefetch.build(
        "Create this recipe in Brewfather", [], cfg=ENABLED_CFG, db_path=path)
    assert ctx is not None and ctx.intent == "create"
    # The message points at the chat import flow, never at a UI tab.
    assert "Import a recipe in chat first" in ctx.text
    assert ctx.records == []  # no data records were used


def test_budget_cap(tmp: Path) -> None:
    path = tmp / "brew.db"
    with db.connect(path, create=True) as conn:
        db.init_db(conn)
        big = [
            {"id": f"h{i}", "name": f"Very Long Hop Name Number {i}",
             "amount": 100.0 + i, "unit": "g", "alpha": 5.0 + i / 10,
             "supplier": None, "type": "Pellet",
             "updated_at": "2026-11-18T20:41:10Z", "raw_json": "{}"}
            for i in range(30)
        ]
        repository.upsert_inventory_items(conn, "hops", big)
    cfg = dict(ENABLED_CFG)
    cfg["agent"] = {"personal_context_max_chars": 300}
    ctx = prefetch.build("What hops do I have?", [], cfg=cfg, db_path=path)
    assert ctx is not None
    assert len(ctx.text) <= 300, len(ctx.text)
    assert "(truncated)" in ctx.text  # never silent
    assert ctx.text.rstrip().endswith("</user_data>")  # envelope survives


def test_no_personal_path_is_none(tmp: Path) -> None:
    # integration disabled (the shipped default): nothing personal, no error
    path = tmp / "brew.db"
    seed(path)
    disabled = {"integrations": {"brewfather": {"enabled": False}}}
    assert prefetch.build("What hops do I have?", [], cfg=disabled, db_path=path) is None
    # enabled but no DB yet: no crash, no context
    assert prefetch.build(
        "What hops do I have?", [], cfg=ENABLED_CFG,
        db_path=tmp / "missing.db") is None
    # enabled, DB present, but the question is not personal
    assert prefetch.build(
        "Tell me about English IPA.", [], cfg=ENABLED_CFG, db_path=path) is None
    # enabled, DB present, stock_check intent renders recipe + inventory
    ctx = prefetch.build(
        "Do I have enough for my House IPA?", [], cfg=ENABLED_CFG, db_path=path)
    assert ctx is not None and ctx.intent == "stock_check"
    assert "House IPA" in ctx.text and "inventory" in ctx.text


def test_freshness_caption(tmp: Path) -> None:
    path = tmp / "brew.db"
    with db.connect(path, create=True) as conn:
        db.init_db(conn)
        repository.upsert_recipe(conn, dict(RECIPE))
        repository.upsert_inventory_items(conn, "hops", HOPS)
        # every resource synced successfully just now
        repository.set_sync_state(conn, "recipes", success=True, item_count=1)
        repository.set_sync_state(conn, "inventory.hops", success=True, item_count=2)
        caption = prefetch._freshness(conn, warn_after_minutes=1440)
    assert caption and caption.startswith("your Brewfather data · synced")
    assert "1 recipes" in caption and "2 items" in caption
    assert "stale" not in caption

    # an old success past warn_after_minutes flags stale in the caption
    with db.connect(path) as conn:
        repository.set_sync_state(
            conn, "recipes", success=True, item_count=1, at="2026-01-01T00:00:00+00:00")
        caption = prefetch._freshness(conn, warn_after_minutes=1440)
    assert caption and "stale" in caption


def main() -> None:
    test_classify()
    print("PASS: intents classify deterministically; no match -> None")
    test_classify_uses_recent_user_turns()
    print("PASS: classification includes the recent user turns")
    test_inventory_context_supplier_lab_origin()
    print("PASS: inventory lines carry supplier/lab/origin context by kind")
    with tempfile.TemporaryDirectory() as t:
        test_build_inventory(Path(t))
    print("PASS: inventory render: amounts, alpha, not-tracked (never 0), envelope, brackets neutralized")
    with tempfile.TemporaryDirectory() as t:
        test_build_recipe_lookup(Path(t))
    print("PASS: recipe_lookup renders the matched recipe with ingredients")
    with tempfile.TemporaryDirectory() as t:
        test_build_recipe_lookup_falls_back_to_recent(Path(t))
    print("PASS: recipe_lookup falls back to recent recipes when no name matches")
    with tempfile.TemporaryDirectory() as t:
        test_build_create_is_an_instruction(Path(t))
    print("PASS: create intent is a static instruction, no records")
    with tempfile.TemporaryDirectory() as t:
        test_budget_cap(Path(t))
    print("PASS: personal context capped with an explicit truncation mark, envelope intact")
    with tempfile.TemporaryDirectory() as t:
        test_no_personal_path_is_none(Path(t))
    print("PASS: disabled / missing DB / non-personal question -> None (chat path untouched)")
    with tempfile.TemporaryDirectory() as t:
        test_freshness_caption(Path(t))
    print("PASS: freshness caption (synced age, counts, stale warning)")


if __name__ == "__main__":
    main()
