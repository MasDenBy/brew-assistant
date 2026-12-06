"""Offline checks for the Brewfather mapper (fixtures -> repository rows).

Covers (PERSONAL_DATA_IMPLEMENTATION_PLAN.md W2):
- fixture recipes map to rows: style name extracted, scalars, derived
  ingredient rows with the documented units (fermentables kg, hops g,
  yeasts/miscs explicit unit)
- fields we do not model (equipment, mash) survive inside raw_json and are
  otherwise ignored (plan §3.2)
- missing fields stay None (no invention, no zero-filling)
- inventory fixtures: `inventory` is the stock amount; `inventory: null`
  stays None ("not tracked", never 0, plan §4.2)

Run: .venv\\Scripts\\python.exe tests\\test_brewfather_mapper.py
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from integrations.brewfather import mapper  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures" / "brewfather"


def load(name: str):
    with open(FIXTURES / name, encoding="utf-8") as f:
        return json.load(f)


def test_recipe_row() -> None:
    api = load("recipes_page1.json")[0]
    row = mapper.recipe_row(api)
    assert row["id"] == "rec_house_ipa_001"
    assert row["name"] == "House IPA"
    assert row["style_name"] == "American IPA"  # extracted from the style object
    assert row["type"] == "All Grain"
    assert row["batch_size"] == 19 and row["boil_time"] == 60
    assert row["efficiency"] == 72
    assert row["og"] == 1.062 and row["fg"] == 1.012
    assert row["abv"] == 6.5 and row["ibu"] == 65 and row["color"] == 8.6
    assert row["updated_at"] == "2026-11-20T18:12:44.123Z"
    # raw_json round-trips the whole object (source of truth for re-render)
    assert json.loads(row["raw_json"]) == api
    # equipment is out of scope: it lives in raw_json and maps to nothing
    assert "Brewzilla 35 L" in row["raw_json"]
    assert not any("equipment" in str(col) for col in row if col != "raw_json")

    fers = row["fermentables"]
    assert fers == [
        {"name": "Pale Ale Malt", "amount_kg": 5.4, "type": "Grain",
         "color": 3.0, "supplier": "Castle Malting"},
        {"name": "Crystal 40", "amount_kg": 0.35, "type": "Grain",
         "color": 40.0, "supplier": "Castle Malting"},
    ]
    hops = row["hops"]
    assert hops[0] == {"name": "Cascade", "amount_g": 30, "use": "Boil",
                       "time": 60, "time_unit": "min", "alpha": 6.4}
    assert hops[1] == {"name": "Citra", "amount_g": 50, "use": "Dry Hop",
                       "time": 3, "time_unit": "day", "alpha": 12.0}
    yeasts = row["yeasts"]
    assert yeasts[0]["unit"] == "pkg" and yeasts[0]["lab"] == "Fermentis"
    assert yeasts[0]["attenuation"] == 81.0
    miscs = row["miscs"]
    assert miscs[0] == {"name": "Irish Moss", "amount": 1, "unit": "tsp",
                        "use": "Boil"}


def test_recipe_row_keeps_mash_in_raw_json() -> None:
    api = load("recipes_page1.json")[1]
    row = mapper.recipe_row(api)
    assert row["style_name"] == "Irish Stout"
    assert row["updated_at"] == "2026-11-10T09:03:01.000Z"
    assert json.loads(row["raw_json"])["mash"]["name"] == \
        "Single Infusion, Medium Body"
    assert not any(key in row for key in ("mash", "fermentation", "water"))


def test_recipe_row_missing_fields_stay_none() -> None:
    row = mapper.recipe_row({"_id": "x", "name": "Bare Recipe"})
    assert row["style_name"] is None
    assert row["og"] is None and row["abv"] is None
    assert row["updated_at"] is None
    assert row["fermentables"] == [] and row["hops"] == []
    assert row["yeasts"] == [] and row["miscs"] == []
    assert row["raw_json"] == '{"_id": "x", "name": "Bare Recipe"}'


def test_inventory_rows() -> None:
    hops = mapper.inventory_rows(load("inventory_hops.json"), "hops")
    assert hops[0] == {
        "id": "inv_citra_001", "name": "Citra (US)", "amount": 425,
        "unit": "g", "alpha": 12.0, "supplier": "Yakima Farmer",
        "origin": "US", "lab": None,
        "type": "Pellet", "updated_at": "2026-11-18T20:41:10.000Z",
        "raw_json": hops[0]["raw_json"],
    }
    assert json.loads(hops[0]["raw_json"])["inventory"] == 425
    # the user added Cascade but never tracked stock: None, never 0
    assert hops[1]["amount"] is None
    assert hops[2]["amount"] == 90 and hops[2]["unit"] == "g"

    fers = mapper.inventory_rows(load("inventory_fermentables.json"), "fermentables")
    assert fers[0]["amount"] == 3.2 and fers[0]["unit"] == "kg"
    assert fers[1]["amount"] is None and fers[1]["supplier"] == "Simpsons"

    yeasts = mapper.inventory_rows(load("inventory_yeasts.json"), "yeasts")
    assert yeasts[0]["amount"] == 2 and yeasts[0]["unit"] == "pkg"
    assert yeasts[0]["lab"] == "Fermentis"
    assert yeasts[1]["amount"] is None and yeasts[1]["unit"] == "pkg"

    miscs = mapper.inventory_rows(load("inventory_miscs.json"), "miscs")
    assert miscs[0]["unit"] == "tsp" and miscs[1]["unit"] == "g"
    assert miscs[1]["name"] == "Calcium Chloride"


def test_inventory_row_missing_unit_and_dates() -> None:
    row = mapper.inventory_row({"_id": "y1", "name": "Mystery Yeast"}, "yeasts")
    assert row["unit"] is None  # no guessing: item carries no unit
    assert row["updated_at"] is None
    assert row["amount"] is None


def main() -> None:
    test_recipe_row()
    print("PASS: recipe fixture -> row (style, scalars, derived units, raw_json round-trip)")
    test_recipe_row_keeps_mash_in_raw_json()
    print("PASS: mash/equipment stay inside raw_json, no modeled columns")
    test_recipe_row_missing_fields_stay_none()
    print("PASS: missing recipe fields stay None, empty ingredient lists")
    test_inventory_rows()
    print("PASS: inventory fixtures -> rows; inventory:null stays None; units per kind")
    test_inventory_row_missing_unit_and_dates()
    print("PASS: missing unit/dates/stock -> None (no guessing)")


if __name__ == "__main__":
    main()
