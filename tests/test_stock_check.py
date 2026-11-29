"""Offline checks for the deterministic stock coverage (plan §10, W5).

Covers: covered / short / untracked ("not tracked in Brewfather", never
"0 g"), multiple hop lots summed with the alpha spread flagged, float
tolerance, unit mismatch (never guessed), alias-guided matching, the
compact coverage rendering, and "what can I brew" ranking. All arithmetic
in code; no LLM.

Run: .venv\\Scripts\\python.exe tests\\test_stock_check.py
"""
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from personal import db, repository, stock  # noqa: E402

RECIPE = {
    "id": "r1", "name": "House IPA", "style_name": "American IPA",
    "type": "All Grain", "batch_size": 19.0, "boil_time": 60.0,
    "efficiency": 72.0, "og": 1.062, "fg": 1.012, "abv": 6.5, "ibu": 65.0,
    "color": 8.6, "updated_at": None, "raw_json": "{}",
    "fermentables": [
        {"name": "Pale Ale Malt", "amount_kg": 5.4, "type": "Grain",
         "color": 3.0, "supplier": None},
    ],
    "hops": [
        {"name": "Citra", "amount_g": 50.0, "use": "Dry Hop", "time": 3,
         "time_unit": "day", "alpha": 12.0},
        {"name": "Cascade", "amount_g": 30.0, "use": "Boil", "time": 60,
         "time_unit": "min", "alpha": 6.4},
    ],
    "yeasts": [
        {"name": "US-05", "amount": 1, "unit": "pkg", "form": "Dry",
         "lab": "Fermentis", "attenuation": 81.0},
    ],
    "miscs": [
        {"name": "Irish Moss", "amount": 1, "unit": "tsp", "use": "Boil"},
    ],
}


def hop(id: str, name: str, amount, alpha=12.0) -> dict:
    return {"id": id, "name": name, "amount": amount, "unit": "g",
            "alpha": alpha, "supplier": None, "type": "Pellet",
            "updated_at": None, "raw_json": "{}"}


def seed(path: Path, hops=None, yeasts_unit="pkg") -> None:
    with db.connect(path, create=True) as conn:
        db.init_db(conn)
        repository.upsert_recipe(conn, dict(RECIPE))
        repository.upsert_inventory_items(conn, "hops", hops if hops is not None else [
            hop("h1", "Citra (US)", 425.0),
            hop("h2", "Cascade", None, alpha=6.4),  # added, stock never tracked
        ])
        repository.upsert_inventory_items(conn, "fermentables", [
            {"id": "f1", "name": "Pale Ale Malt", "amount": 3.2, "unit": "kg",
             "alpha": None, "supplier": None, "type": "Grain",
             "updated_at": None, "raw_json": "{}"},
        ])
        repository.upsert_inventory_items(conn, "yeasts", [
            {"id": "y1", "name": "US-05", "amount": 2, "unit": yeasts_unit,
             "alpha": None, "supplier": "Fermentis", "type": "Dry",
             "updated_at": None, "raw_json": "{}"},
        ])
        # no miscs in inventory -> Irish Moss untracked


def statuses_by_name(lines):
    return {line.name: line for line in lines}


def test_statuses(tmp: Path) -> None:
    path = tmp / "brew.db"
    seed(path)
    with db.connect(path) as conn:
        recipe = repository.get_recipe(conn, "r1")
        by_name = statuses_by_name(stock.check_recipe_stock(conn, recipe))

        citra = by_name["Citra"]
        assert citra.status == stock.COVERED
        assert citra.on_hand == 425.0 and citra.required == 50.0

        cascade = by_name["Cascade"]
        assert cascade.status == stock.UNTRACKED
        assert "not tracked in Brewfather" in cascade.detail

        pale = by_name["Pale Ale Malt"]
        assert pale.status == stock.SHORT
        assert pale.on_hand == 3.2 and pale.required == 5.4
        assert "2.2 kg missing" in pale.detail

        yeast = by_name["US-05"]
        assert yeast.status == stock.COVERED  # 2 pkg on hand, 1 needed

        moss = by_name["Irish Moss"]
        assert moss.status == stock.UNTRACKED  # no miscs tracked at all


def test_multiple_lots_sum_with_alpha_spread(tmp: Path) -> None:
    path = tmp / "brew.db"
    seed(path, hops=[
        hop("h1", "Citra (US)", 200.0, alpha=12.0),
        hop("h2", "Citra (US)", 225.0, alpha=13.5),  # second lot, newer alpha
        hop("h3", "Cascade", None, alpha=6.4),
    ])
    with db.connect(path) as conn:
        recipe = repository.get_recipe(conn, "r1")
        lines = stock.check_recipe_stock(conn, recipe)
        citra = statuses_by_name(lines)["Citra"]
        assert citra.status == stock.COVERED
        assert citra.on_hand == 425.0  # grams summed across lots (a stock fact)
        assert "different alpha" in citra.detail  # spread flagged...
        assert "not recalculated" in citra.detail  # ...never recomputed


def test_float_tolerance(tmp: Path) -> None:
    path = tmp / "brew.db"
    seed(path, hops=[hop("h1", "Citra (US)", 50.0000001)])
    with db.connect(path) as conn:
        recipe = repository.get_recipe(conn, "r1")
        citra = statuses_by_name(
            stock.check_recipe_stock(conn, recipe))["Citra"]
        assert citra.status == stock.COVERED  # 1e-7 over is not "short"


def test_unit_mismatch(tmp: Path) -> None:
    path = tmp / "brew.db"
    seed(path, yeasts_unit="g")  # stock recorded in g, recipe wants pkg
    with db.connect(path) as conn:
        recipe = repository.get_recipe(conn, "r1")
        yeast = statuses_by_name(stock.check_recipe_stock(conn, recipe))["US-05"]
        assert yeast.status == stock.UNIT_MISMATCH
        assert "not compared" in yeast.detail


def test_alias_guided_match(tmp: Path) -> None:
    path = tmp / "brew.db"
    seed(path, hops=[hop("h1", "Citra (US)", 425.0)])
    with db.connect(path) as conn:
        # rename the recipe line to an odd product name; the learned alias
        # ("Citra Pellet T90" -> "Citra (US)") is what makes it match
        conn.execute(
            "UPDATE recipe_hops SET name = 'Citra Pellet T90' "
            "WHERE recipe_id = 'r1' AND name = 'Citra'")
        recipe = repository.get_recipe(conn, "r1")
        aliases = {"hops": {
            matching_norm("Citra Pellet T90"): matching_norm("Citra (US)")}}
        lines = stock.check_recipe_stock(conn, recipe, aliases_by_kind=aliases)
        citra = statuses_by_name(lines)["Citra Pellet T90"]
        assert citra.status == stock.COVERED


def matching_norm(name: str) -> str:
    from personal.matching import normalize_name
    return normalize_name(name)


def test_render_coverage(tmp: Path) -> None:
    path = tmp / "brew.db"
    seed(path)
    with db.connect(path) as conn:
        recipe = repository.get_recipe(conn, "r1")
        text = stock.render_coverage(stock.check_recipe_stock(conn, recipe))
    assert "Citra: covered (425 g on hand)" in text
    assert "Cascade: not tracked in Brewfather" in text
    assert "Pale Ale Malt: SHORT (needs 5.4 kg, you have 3.2 kg, 2.2 kg missing)" in text
    assert "0 g" not in text  # never "you have 0"


def test_rank_brewable(tmp: Path) -> None:
    path = tmp / "brew.db"
    seed(path)
    with db.connect(path) as conn:
        # a second recipe whose only ingredient is fully covered
        repository.upsert_recipe(conn, dict(RECIPE, id="r2", name="Session Beer",
                                             fermentables=[], hops=[
                                                 {"name": "Citra", "amount_g": 10.0,
                                                  "use": "Dry Hop", "time": 3,
                                                  "time_unit": "day", "alpha": 12.0}],
                                             yeasts=[], miscs=[]))
        ranked = stock.rank_brewable(conn)
    assert ranked[0]["name"] == "Session Beer" and ranked[0]["gaps"] == 0
    assert ranked[1]["name"] == "House IPA" and ranked[1]["gaps"] >= 2


def main() -> None:
    with tempfile.TemporaryDirectory() as t:
        test_statuses(Path(t))
    print("PASS: covered / short / untracked statuses with amounts and difference")
    with tempfile.TemporaryDirectory() as t:
        test_multiple_lots_sum_with_alpha_spread(Path(t))
    print("PASS: multiple lots sum grams; alpha spread flagged, never recalculated")
    with tempfile.TemporaryDirectory() as t:
        test_float_tolerance(Path(t))
    print("PASS: float tolerance (1e-7 over required is covered)")
    with tempfile.TemporaryDirectory() as t:
        test_unit_mismatch(Path(t))
    print("PASS: unit mismatch reported, never compared by guessing")
    with tempfile.TemporaryDirectory() as t:
        test_alias_guided_match(Path(t))
    print("PASS: learned alias guides the match (Citra Pellet T90 -> Citra (US))")
    with tempfile.TemporaryDirectory() as t:
        test_render_coverage(Path(t))
    print("PASS: coverage rendering; never renders '0 g'")
    with tempfile.TemporaryDirectory() as t:
        test_rank_brewable(Path(t))
    print("PASS: 'what can I brew' ranks by gaps (deterministic)")


if __name__ == "__main__":
    main()
