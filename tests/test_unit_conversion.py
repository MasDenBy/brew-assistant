"""Offline checks for deterministic unit conversion (plan W5).

Covers: gal/lb/oz/°F -> metric with the original retained beside the
converted value and marked converted; household units/fractions stay raw
with a null amount and flagged; °F->°C math; fraction parsing; the
no-guess rule for unknown units.

Run: .venv\\Scripts\\python.exe tests\\test_unit_conversion.py
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from personal import units  # noqa: E402


def test_lengths() -> None:
    assert units.to_l(5, "gallons") == 18.92705892
    assert units.to_l(5, "gal") == 18.92705892
    assert units.to_l(19, "l") == 19.0
    assert units.to_l(19, "L") == 19.0
    assert units.to_l(500, "ml") == 0.5
    assert units.to_l(6.5, "qt") is not None
    assert units.to_l(2, "kg") is None  # mass is not volume: no guessing


def test_masses() -> None:
    assert units.to_kg(7.7, "lbs.") == 3.492661249
    assert units.to_kg(1, "lb") == 0.45359237
    assert units.to_kg(1000, "g") == 1.0
    assert units.to_kg(16, "oz") == 0.45359237
    assert units.to_g(0.42, "oz.") == 11.906799712500002
    assert units.to_kg(2, "l") is None  # volume is not mass


def test_temperatures() -> None:
    assert units.to_c(151, "F") == 66.11111111111111
    assert units.to_c(66, "°F") == 18.88888888888889
    assert units.to_c(66, "C") == 66.0
    assert units.to_c(212, "fahrenheit") == 100.0
    assert units.to_c(50, "stC") is None  # unknown unit: never guessed


def test_convert_amount_marks_converted() -> None:
    # lbs -> kg, original retained by the caller, converted=True
    assert units.convert_amount(7.7, "lbs.") == (3.4927, "kg", True)
    # small masses render in g (hops)
    assert units.convert_amount(0.42, "oz.") == (11.91, "g", True)
    assert units.convert_amount(14, "g") == (14.0, "g", True)
    # volumes -> L
    assert units.convert_amount(5, "gallons") == (18.9271, "L", True)
    # household unit: raw, amount None -> flagged, never guessed
    assert units.convert_amount(None, "cup") == (None, "cup", False)
    assert units.convert_amount(0.75, "cup") == (None, "cup", False)
    assert units.convert_amount(1, "pkg") == (1.0, "pkg", False)  # Brewfather-native: kept
    assert units.convert_amount(2, "items") == (2.0, "items", False)
    assert units.convert_amount(None, None) == (None, None, False)


def test_convert_ingredient_amount_is_kind_specific() -> None:
    # Payloads omit fermentable/hop units: never use display-scale guessing.
    assert units.convert_ingredient_amount(100, "g", "hops") == (100.0, "g", True)
    assert units.convert_ingredient_amount(200, "g", "hops") == (200.0, "g", True)
    assert units.convert_ingredient_amount(0.5, "kg", "hops") == (500.0, "g", True)
    assert units.convert_ingredient_amount(50, "g", "fermentables") == (0.05, "kg", True)
    assert units.convert_ingredient_amount(1, "pkg", "yeasts") == (1.0, "pkg", False)
    assert units.convert_ingredient_amount(100, "g", "hops")[0] != \
        units.convert_amount(100, "g")[0]


def test_extraction_uses_kind_specific_conversion() -> None:
    from personal import extract
    spec = {
        "fermentables": [{"name": "Crystal", "amount": 50.0, "unit": "g",
                          "original": None, "converted": False}],
        "hops": [{"name": "Cascade", "amount": 100.0, "unit": "g",
                  "original": None, "converted": False}],
        "yeasts": [], "miscs": [],
    }
    converted = extract._convert(spec)
    assert converted["hops"][0]["amount"] == 100.0
    assert converted["hops"][0]["unit"] == "g"
    assert converted["fermentables"][0]["amount"] == 0.05
    assert converted["fermentables"][0]["unit"] == "kg"


def test_household_units_are_raw() -> None:
    for raw in ("cup", "cups", "tsp", "tbsp", "pkg", "items"):
        assert units.normalize_unit(raw) in units.RAW_UNITS or \
            units.to_kg(1, raw) is None
    assert units.convert_amount(3, "tsp") == (None, "tsp", False)


def test_parse_fraction() -> None:
    assert units.parse_fraction("3/4") == 0.75
    assert units.parse_fraction("0.75") == 0.75
    assert units.parse_fraction("2/8") == 0.25
    assert units.parse_fraction("3/0") is None
    assert units.parse_fraction("abc") is None
    assert units.parse_fraction("") is None


def test_convert_temperature_wrapper() -> None:
    assert units.convert_temperature(151, "F") == (66.11, "°C", True)
    assert units.convert_temperature(66, "C") == (66.0, "°C", False)  # already metric
    assert units.convert_temperature(None, "F") == (None, "F", False)
    assert units.convert_temperature(50, "parsec") == (None, "parsec", False)


def main() -> None:
    test_lengths()
    print("PASS: volumes gal/l/ml/qt -> L; cross-dimension units refused")
    test_masses()
    print("PASS: masses lb/oz/g -> kg/g; cross-dimension units refused")
    test_temperatures()
    print("PASS: F/C -> °C; unknown unit refused")
    test_convert_amount_marks_converted()
    print("PASS: convert_amount -> (metric, unit, converted); small masses in g; raw units flagged")
    test_convert_ingredient_amount_is_kind_specific()
    print("PASS: ingredient conversion keeps hops in g and fermentables in kg at every scale")
    test_extraction_uses_kind_specific_conversion()
    print("PASS: extraction applies kind-specific conversion before draft storage")
    test_household_units_are_raw()
    print("PASS: household units stay raw, never converted")
    test_parse_fraction()
    print("PASS: fraction parsing incl. div-by-zero and garbage")
    test_convert_temperature_wrapper()
    print("PASS: convert_temperature marks conversions and passes metric through")


if __name__ == "__main__":
    main()
