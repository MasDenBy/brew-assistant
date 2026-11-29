"""Deterministic process-plan renderer (PERSONAL_DATA_PLAN.md §11.1).

render_plan(spec) turns an extracted recipe spec into an ordered plan
(prepare -> mash -> sparge -> boil -> knockout/chill -> ferment -> package).
It repeats ONLY stated values and writes "not stated" for gaps; the LLM
never writes the plan, so it cannot invent a temperature or a time. Multiple
yeast options stay options — they are listed, never picked.
"""
from __future__ import annotations

from personal.render import fmt_num, neutralize_brackets

NOT_STATED = "not stated"


def render_plan(spec: dict) -> str:
    """Ordered brewing plan from the extracted spec (deterministic)."""
    spec = spec or {}
    steps: list[tuple[str, str]] = []

    attribution = spec.get("source_attribution")
    prepare = f"Source: {attribution}" if attribution else NOT_STATED
    steps.append(("Prepare", prepare))

    mash = spec.get("mash") or {}
    mash_bits = _mash_bits(mash)
    steps.append(("Mash", mash_bits))
    sparge = mash.get("sparge") or {}
    sparge_bits = []
    if sparge.get("water_l") is not None:
        sparge_bits.append(f"{fmt_num(sparge['water_l'])} L")
    if sparge.get("temp_c") is not None:
        sparge_bits.append(f"{fmt_num(sparge['temp_c'])} °C")
    steps.append(("Sparge", ", ".join(sparge_bits) or NOT_STATED))

    boil = spec.get("boil") or {}
    boil_bits = []
    if boil.get("duration_min") is not None:
        boil_bits.append(f"{fmt_num(boil['duration_min'])} min")
    if boil.get("notes"):
        boil_bits.append(str(boil["notes"]))
    steps.append(("Boil", ", ".join(boil_bits) or NOT_STATED))

    steps.append(("Knockout/chill", _clean(boil.get("knockout_notes")) or NOT_STATED))

    fermentation = spec.get("fermentation") or {}
    ferm_bits = []
    if fermentation.get("temp_c") is not None:
        ferm_bits.append(f"{fmt_num(fermentation['temp_c'])} °C")
    if fermentation.get("duration_days") is not None:
        ferm_bits.append(f"{fmt_num(fermentation['duration_days'])} days")
    if fermentation.get("notes"):
        ferm_bits.append(str(fermentation["notes"]))
    yeasts = spec.get("yeasts") or []
    if yeasts:
        names = []
        for yeast in yeasts:
            label = str(yeast.get("name") or "yeast (name not stated)")
            if yeast.get("amount") is not None:
                label += f" {fmt_num(yeast['amount'])} {yeast.get('unit') or ''}".rstrip()
            names.append(label)
        joiner = " (choose one): " if len(names) > 1 else ": "
        ferm_bits.append("yeast" + joiner + " / ".join(names))
    steps.append(("Ferment", ", ".join(ferm_bits) or NOT_STATED))

    packaging = spec.get("packaging") or {}
    pack_bits = []
    if packaging.get("method"):
        pack_bits.append(str(packaging["method"]))
    if packaging.get("carbonation_volumes") is not None:
        pack_bits.append(f"{fmt_num(packaging['carbonation_volumes'])} vol CO2")
    if packaging.get("priming_sugar"):
        pack_bits.append(f"priming: {packaging['priming_sugar']}")
    if packaging.get("notes"):
        pack_bits.append(str(packaging["notes"]))
    steps.append(("Package", ", ".join(pack_bits) or NOT_STATED))

    lines = [f"{i}. {name} — {neutralize_brackets(detail)}"
             for i, (name, detail) in enumerate(steps, 1)]
    notes = [str(n) for n in (spec.get("process_notes") or []) if str(n).strip()]
    if notes:
        lines.append("")
        lines.append("Notes from the recipe (steps that do not fit a stage):")
        lines.extend(f"- {neutralize_brackets(n)}" for n in notes)
    return "\n".join(lines)


def _mash_bits(mash: dict) -> str:
    bits = []
    if mash.get("type"):
        bits.append(str(mash["type"]))
    if mash.get("temp_c") is not None:
        bits.append(f"{fmt_num(mash['temp_c'])} °C")
    if mash.get("duration_min") is not None:
        bits.append(f"{fmt_num(mash['duration_min'])} min")
    if mash.get("water_l") is not None:
        bits.append(f"{fmt_num(mash['water_l'])} L")
    if mash.get("notes"):
        bits.append(str(mash["notes"]))
    return ", ".join(bits) or NOT_STATED


def _clean(value) -> str | None:
    text = str(value or "").strip()
    return text or None
