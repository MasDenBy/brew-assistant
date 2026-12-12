"""Deterministic unit conversion for recipe intake (plan §11.1, §18.11).

Unit MATH only — never beer-stat arithmetic (IBU/ABV/SRM stay forbidden).
Target system: `intake.unit_system` (default metric; Brewfather is metric).
The original value travels beside the converted one and the user edits the
result; household units with no exact conversion ("3/4 cup") stay raw with
a null numeric amount and are flagged for editing.

When the source text already states the metric value ("5 gallons (19
liters)"), `stated_metric` prefers that stated value verbatim over
converting the imperial side (which would yield 18.9271 L).
"""
from __future__ import annotations

import re

# Volume / mass / temperature factors into the metric target.
_LENGTH_TO_L = {"l": 1.0, "liter": 1.0, "liters": 1.0, "litre": 1.0, "litres": 1.0,
                "gal": 3.785411784, "gallon": 3.785411784, "gallons": 3.785411784,
                "ml": 0.001, "milliliter": 0.001, "milliliters": 0.001,
                "pt": 0.473176473, "pint": 0.473176473, "pints": 0.473176473,
                "qt": 0.946352946, "quart": 0.946352946, "quarts": 0.946352946}
_MASS_TO_KG = {"kg": 1.0, "kilogram": 1.0, "kilograms": 1.0,
               "g": 0.001, "gram": 0.001, "grams": 0.001,
               "lb": 0.45359237, "lbs": 0.45359237, "pound": 0.45359237,
               "pounds": 0.45359237, "oz": 0.028349523125,
               "ounce": 0.028349523125, "ounces": 0.028349523125}
_TEMP_TO_C = {"f": "F", "°f": "F", "fahrenheit": "F", "c": "C", "°c": "C", "celsius": "C"}

# Household/other units that must NOT be converted: they stay raw with a
# null numeric amount and are flagged for user editing (plan §18.8).
RAW_UNITS = frozenset("""
    cup cups tsp tbsp tablespoon teaspoons teaspoon piece pieces each
    aaui aau
""".split())

# Brewfather-native NON-metric units (in the API's unit enum): the numeric
# amount is meaningful and kept as-is — nothing to convert.
PRESERVED_UNITS = frozenset({"pkg", "package", "packages", "items", "drops"})

# Metric spellings used by stated-metric preference and is_metric().
_METRIC_VOLUME = frozenset({"l", "liter", "liters", "litre", "litres",
                            "ml", "milliliter", "milliliters"})
_METRIC_MASS = frozenset({"kg", "kilogram", "kilograms", "g", "gram", "grams"})
_METRIC_TEMP = frozenset({"c", "celsius", "centigrade"})

# "7.7 lbs. (3.5 kg)" -> [("7.7", "lbs."), ("3.5", "kg")]. Dot decimals only:
# a comma would make "1,000 g" ambiguous (1.0 vs 1000 g), so European
# comma-decimal text simply yields no pairs and falls back to conversion.
_PAIR_RE = re.compile(r"(\d+(?:\.\d+)?)\s*°?\s*([A-Za-z][A-Za-z]*\.?)")


def normalize_unit(unit: str | None) -> str:
    """'Lbs.'/'lbs'/'LB' -> 'lb'; '°F'/'F' -> 'F'; unknown stays lowered."""
    return (unit or "").strip().lower().replace("°", "").rstrip(".")


def to_l(amount: float, unit: str) -> float | None:
    return _LENGTH_TO_L.get(normalize_unit(unit)) and amount * _LENGTH_TO_L[normalize_unit(unit)]


def to_kg(amount: float, unit: str) -> float | None:
    factor = _MASS_TO_KG.get(normalize_unit(unit))
    return amount * factor if factor else None


def to_g(amount: float, unit: str) -> float | None:
    kg = to_kg(amount, unit)
    return kg * 1000 if kg is not None else None


def to_c(amount: float, unit: str) -> float | None:
    """Temperature to °C; F and C inputs only — never a guess."""
    u = normalize_unit(unit)
    if u in ("f", "fahrenheit"):
        return (amount - 32.0) * 5.0 / 9.0
    if u in ("c", "celsius", "centigrade"):
        return float(amount)
    return None


def convert_amount(amount: float | None, unit: str | None) -> tuple[float | None, str | None, bool]:
    """(amount, unit) as written -> (metric_amount, metric_unit, converted).

    Volume -> L; mass -> kg (small masses -> g, e.g. hops). Brewfather-
    native non-metric units (pkg/items/drops) keep the amount and the unit,
    marked not-converted. Household/unconvertible units ("3/4 cup", AAU)
    return a NULL amount with the original unit — flagged for user editing,
    never guessed (plan §18.8). Mass keeps the SOURCE scale converted
    exactly (lb -> kg, oz -> g) so amounts stay comparable with Brewfather
    inventory (fermentables kg, hops g).

    Converted values use display rounding (2 decimals L/kg, 1 decimal g)
    with a small-value guard; stated metric values are never rounded.
    """
    if amount is None:
        return None, unit, False
    u = normalize_unit(unit)
    if u in _LENGTH_TO_L:
        return sensible_round(amount * _LENGTH_TO_L[u], 2, 4), "L", True
    if u in _MASS_TO_KG:
        kg = amount * _MASS_TO_KG[u]
        # small masses read better in g (oz of hops); keep kg >= 0.1
        if kg < 0.1 and u in ("oz", "ounce", "ounces", "g", "gram", "grams"):
            return sensible_round(kg * 1000, 1, 2), "g", True
        return sensible_round(kg, 2, 4), "kg", True
    if u in PRESERVED_UNITS:
        return float(amount), u, False
    return None, unit, False  # household/unconvertible: raw, flagged


def convert_ingredient_amount(
    amount: float | None,
    unit: str | None,
    kind: str,
) -> tuple[float | None, str | None, bool]:
    """Convert one ingredient using Brewfather's kind-specific conventions.

    Fermentable payloads omit their unit and therefore must always be kg;
    hop payloads likewise must always be g. The generic converter chooses a
    display-friendly scale and is not sufficient for either kind. Yeasts and
    miscs retain their explicit units and use the generic conversion rules.
    """
    if amount is None:
        return None, unit, False
    if kind == "hops":
        grams = to_g(amount, str(unit or ""))
        return (sensible_round(grams, 1, 2), "g", True) if grams is not None \
            else (None, unit, False)
    if kind == "fermentables":
        kg = to_kg(amount, str(unit or ""))
        return (sensible_round(kg, 2, 4), "kg", True) if kg is not None \
            else (None, unit, False)
    return convert_amount(amount, unit)


def sensible_round(value: float, coarse: int, fine: int) -> float:
    """Coarse display rounding with a small-value guard.

    2 decimals for L/kg keeps drafts readable ("3.49 kg", not "3.4927"),
    but a tiny amount must not coarse-round into a wrong one: 0.005 kg
    (5 g) rounds to 0.01 kg at 2 decimals — double the amount. When the
    coarse rounding would move the value by more than 5%, the finer
    precision is kept instead.
    """
    rounded = round(value, coarse)
    if value == 0 or abs(value - rounded) <= abs(value) * 0.05:
        return rounded
    return round(value, fine)


def is_metric(unit: str | None) -> bool:
    """True for metric volume/mass units (L/ml, kg/g); household/imperial False."""
    u = normalize_unit(unit)
    return u in _METRIC_VOLUME or u in _METRIC_MASS


def is_convertible(unit: str | None) -> bool:
    """True when convert_amount would convert this unit (volume or mass).

    Household units (AAU, cup, tsp) and Brewfather-native (pkg/items) stay
    False, so stated-metric preference never fires for raw-unit lines —
    "(12 g)" after a 1.5 AAU amount is a computed equivalent, not the
    primary quantity.
    """
    u = normalize_unit(unit)
    return u in _LENGTH_TO_L or u in _MASS_TO_KG


def stated_metric(original: str | None, target: str | None = None
                  ) -> tuple[float, str] | None:
    """First metric (value, unit) stated in a dual-unit source text.

    Extraction preference: when the author already wrote the metric value
    ("5 gallons (19 liters)", "7.7 lbs. (3.5 kg)"), that stated value wins
    over converting the imperial side (18.9271 L / 3.4927 kg). `target`
    selects the dimension and scale ("L", "kg", "g", "°C"); with target
    None any metric pair matches and volumes rescale ml -> L. The rescale
    is an exact scale shift (454 g -> 0.454 kg) — the stated value is
    never rounded. Returns None when the text states no metric value on
    the requested dimension; the caller then converts as before.
    """
    for raw_value, raw_unit in _PAIR_RE.findall(str(original or "")):
        u = normalize_unit(raw_unit)
        if target == "°C":
            if u in _METRIC_TEMP:
                return float(raw_value), "°C"
            continue  # other dimensions: keep scanning
        if u in _METRIC_VOLUME:
            if target in (None, "L"):
                liters = float(raw_value)
                if u in ("ml", "milliliter", "milliliters"):
                    liters *= 0.001
                return liters, "L"
            continue
        if u in _METRIC_MASS:
            kg = float(raw_value) * _MASS_TO_KG[u]
            if target == "kg":
                return kg, "kg"
            if target == "g":
                return kg * 1000.0, "g"
            if target is None:
                return float(raw_value), u  # stated scale (kg or g)
    return None


def convert_temperature(temp: float | None, unit: str | None) -> tuple[float | None, str | None, bool]:
    if temp is None:
        return None, unit, False
    u = normalize_unit(unit)
    c = to_c(temp, u)
    if c is None:
        return None, unit, False
    return sensible_round(c, 1, 2), "°C", u not in ("c",)


def parse_fraction(text: str) -> float | None:
    """'3/4' -> 0.75; '0.75' -> 0.75; '3/4 cup' -> 0.75 (unit split by caller)."""
    text = str(text or "").strip()
    try:
        if "/" in text:
            numerator, denominator = text.split("/", 1)
            return float(numerator) / float(denominator)
        return float(text)
    except (ValueError, ZeroDivisionError):
        return None
