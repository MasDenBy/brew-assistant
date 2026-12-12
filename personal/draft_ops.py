"""Pure, validated operations on local recipe-draft specification dicts.

No Streamlit, database, network, or LLM calls live here. `apply` always works
on a deep copy: invalid input returns an error and can never partially mutate
the caller's spec. The agent handler persists the returned spec and the
structured operation log entry in one SQLite transaction.
"""
from __future__ import annotations

import copy
import math

from personal import matching, render, units
from personal.extract import RANGES

KINDS = ("fermentables", "hops", "yeasts", "miscs")
OPS = ("set_header", "add_line", "update_line", "remove_line")
HEADER_FIELDS = (
    "name", "style", "type", "batch_size_l", "boil_time_min",
    "efficiency_pct", "source_attribution",
)
NUMERIC_HEADER_FIELDS = {
    "batch_size_l": "batch_size_l",
    "boil_time_min": "boil_time_min",
    "efficiency_pct": "efficiency_pct",
}
LINE_FIELDS = {
    "fermentables": frozenset({"amount", "unit", "use", "time", "time_unit", "original"}),
    "hops": frozenset({"amount", "unit", "use", "time", "time_unit", "alpha", "original"}),
    "yeasts": frozenset({"amount", "unit", "form", "lab", "original"}),
    "miscs": frozenset({"amount", "unit", "use", "time", "time_unit", "original"}),
}
NUMERIC_LINE_FIELDS = {"time": "duration_min", "alpha": "alpha"}
_ALLOWED_ARGS = frozenset({"op", "kind", "name", "field", "value"})


def _error(message: str) -> str:
    return f"error: {message}"


def _number(value, range_key: str, label: str) -> tuple[float | None, str | None]:
    if isinstance(value, bool) or isinstance(value, (dict, list, tuple, set)):
        return None, _error(f"{label} must be a finite number")
    try:
        number = units.parse_fraction(str(value).strip())
    except (TypeError, ValueError):
        number = None
    if number is None or not math.isfinite(number):
        return None, _error(f"{label} must be a finite number, got {value!r}")
    low, high = RANGES[range_key]
    if not low <= number <= high:
        return None, _error(f"{label} must be between {low} and {high}, got {number}")
    return float(number), None


def _text(value) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _line_indexes(spec: dict, kind: str, name: str) -> list[int]:
    target = matching.normalize_name(name)
    return [
        index for index, line in enumerate(spec.get(kind) or [])
        if matching.normalize_name(line.get("name")) == target
    ]


def _current_names(spec: dict, kind: str) -> str:
    names = [str(line.get("name") or "") for line in spec.get(kind) or []]
    return ", ".join(names) if names else "(none)"


def _target_index(spec: dict, kind: str, name: str) -> tuple[int | None, str | None]:
    indexes = _line_indexes(spec, kind, name)
    if not indexes:
        return None, _error(
            f"no {kind} line matches {name!r}; current lines: {_current_names(spec, kind)}"
        )
    if len(indexes) > 1:
        matches = [spec[kind][index].get("name") for index in indexes]
        return None, _error(
            f"{name!r} matches multiple {kind} lines {matches!r}; "
            "rename one of the duplicate lines first"
        )
    return indexes[0], None


def _convert_amount(line: dict, kind: str, amount, unit, original: str) -> str | None:
    numeric, error = _number(amount, "amount", f"{line['name']} amount")
    if error:
        return error
    converted, out_unit, is_converted = units.convert_ingredient_amount(
        numeric, unit, kind
    )
    if converted is None:
        return _error(
            f"{line['name']} amount unit {unit!r} is not convertible for {kind}; "
            "use an exact supported unit or add the line without an amount"
        )
    _, range_error = _number(converted, "amount", f"{line['name']} converted amount")
    if range_error:
        return range_error
    line["amount"] = converted
    line["unit"] = out_unit
    line["original"] = original
    line["converted"] = is_converted
    return None


def _set_header(spec: dict, args: dict) -> str | None:
    field = args.get("field")
    if field not in HEADER_FIELDS:
        return _error(f"set_header field must be one of {', '.join(HEADER_FIELDS)}")
    if "value" not in args:
        return _error("set_header requires value (an empty string clears the field)")
    value = args.get("value")
    if field in NUMERIC_HEADER_FIELDS:
        if isinstance(value, str) and not value.strip():
            spec[field] = None
            return None
        number, error = _number(value, NUMERIC_HEADER_FIELDS[field], field)
        if error:
            return error
        spec[field] = number
    else:
        if isinstance(value, (dict, list, tuple, set)):
            return _error(f"{field} must be text")
        spec[field] = _text(value)
    # The deterministic process plan reads this nested value while the create
    # payload reads the header. Keep both representations in sync.
    if field == "boil_time_min":
        boil = dict(spec.get("boil") or {})
        boil["duration_min"] = spec[field]
        spec["boil"] = boil
    return None


def _new_line(kind: str, name: str) -> dict:
    line = {
        "name": name, "amount": None, "unit": None,
        "original": None, "converted": False,
    }
    if kind in ("fermentables", "hops", "miscs"):
        line.update({"use": None, "time": None, "time_unit": None})
    if kind == "hops":
        line["alpha"] = None
    if kind == "yeasts":
        line.update({"form": None, "lab": None})
    return line


def _update_amount(line: dict, kind: str, value) -> str | None:
    if isinstance(value, str) and not value.strip():
        line.update({"amount": None, "original": None, "converted": False})
        return None
    if isinstance(value, (dict, list, tuple, set)):
        return _error(f"{line['name']} amount must be a number with an optional unit")
    embedded_unit = None
    raw_number = value
    if isinstance(value, str):
        parts = value.strip().split(None, 1)
        raw_number = parts[0]
        embedded_unit = parts[1].strip() if len(parts) == 2 else None
    unit = embedded_unit or line.get("unit")
    if not unit:
        return _error(
            f"{line['name']} amount needs a unit; use a value such as '100 g' or '2 kg'"
        )
    original = f"{raw_number} {unit}".strip()
    return _convert_amount(line, kind, raw_number, unit, original)


def _update_line(spec: dict, args: dict, index: int) -> str | None:
    kind = args["kind"]
    field = args.get("field")
    if field not in LINE_FIELDS[kind]:
        return _error(
            f"update_line field {field!r} is not valid for {kind}; "
            f"allowed: {', '.join(sorted(LINE_FIELDS[kind]))}"
        )
    if "value" not in args:
        return _error("update_line requires value")
    line = spec[kind][index]
    value = args.get("value")
    if field == "amount":
        return _update_amount(line, kind, value)
    if field == "unit":
        unit = _text(value)
        if line.get("amount") is None:
            line["unit"] = unit
            return None
        if not unit:
            return _error(f"{line['name']} unit cannot be empty while an amount is set")
        original = f"{line['amount']} {unit}"
        return _convert_amount(line, kind, line["amount"], unit, original)
    if field in NUMERIC_LINE_FIELDS:
        if isinstance(value, str) and not value.strip():
            line[field] = None
            return None
        number, error = _number(
            value, NUMERIC_LINE_FIELDS[field], f"{line['name']} {field}"
        )
        if error:
            return error
        line[field] = number
        return None
    if isinstance(value, (dict, list, tuple, set)):
        return _error(f"{line['name']} {field} must be text")
    line[field] = _text(value)
    return None


def _refresh_missing_fields(spec: dict, args: dict) -> None:
    """Drop resolved errors for the edited target and rebuild structural gaps."""
    generated = {
        "fermentables: none extracted", "yeasts: none extracted",
        *(f"{field}: not stated" for field in
          ("name", "style", "batch_size_l", "boil_time_min", "og", "fg")),
    }
    target_prefix = None
    if args["op"] == "set_header":
        target_prefix = f"{args['field']}:"
    elif args["op"] in ("update_line", "remove_line"):
        target_prefix = f"{str(args.get('name') or '').strip()}:"
    kept = []
    for message in spec.get("missing_fields") or []:
        text = str(message)
        if text in generated:
            continue
        if target_prefix and text.startswith(target_prefix):
            continue
        kept.append(text)
    for field in ("name", "style", "batch_size_l", "boil_time_min", "og", "fg"):
        if spec.get(field) is None:
            kept.append(f"{field}: not stated")
    if not spec.get("fermentables"):
        kept.append("fermentables: none extracted")
    if not spec.get("yeasts"):
        kept.append("yeasts: none extracted")
    spec["missing_fields"] = kept


def apply(spec: dict, op_args: dict) -> tuple[dict, str | None]:
    """Return `(new_spec, error)` after one validated operation.

    Both success and failure return a deep copy. Callers MUST NOT persist the
    copy when `error` is non-None. Errors start with `error:` for the existing
    bounded-tool degradation convention.
    """
    new_spec = copy.deepcopy(spec) if isinstance(spec, dict) else {}
    if not isinstance(spec, dict):
        return new_spec, _error("draft spec must be an object")
    if not isinstance(op_args, dict):
        return new_spec, _error("operation arguments must be an object")
    unknown = set(op_args) - _ALLOWED_ARGS
    if unknown:
        return new_spec, _error(f"unknown operation arguments: {sorted(unknown)}")
    op = op_args.get("op")
    if op not in OPS:
        return new_spec, _error(f"op must be one of {', '.join(OPS)}")

    if op == "set_header":
        error = _set_header(new_spec, op_args)
    else:
        kind = op_args.get("kind")
        if kind not in KINDS:
            return new_spec, _error(f"kind must be one of {', '.join(KINDS)}")
        name = _text(op_args.get("name"))
        if not name or not matching.normalize_name(name):
            return new_spec, _error("line name must be non-empty and distinctive")
        new_spec.setdefault(kind, [])
        if op == "add_line":
            if _line_indexes(new_spec, kind, name):
                return new_spec, _error(f"{kind} already contains a line named {name!r}")
            new_spec[kind].append(_new_line(kind, name))
            error = None
        else:
            index, error = _target_index(new_spec, kind, name)
            if error:
                return new_spec, error
            if op == "remove_line":
                removed = new_spec[kind].pop(index)
                op_args = dict(op_args, name=removed.get("name") or name)
            else:
                error = _update_line(new_spec, op_args, index)

    if error:
        return new_spec, error
    _refresh_missing_fields(new_spec, op_args)
    return new_spec, None


def _display(value) -> str:
    if value is None or value == "":
        return "not stated"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return render.fmt_num(value)
    return str(value)


def change_line(before: dict, after: dict, op_args: dict) -> str:
    """Deterministic user-visible echo for one successfully applied edit."""
    op = op_args["op"]
    if op == "set_header":
        field = op_args["field"]
        return (
            f"changed header {field}: {_display(before.get(field))} -> "
            f"{_display(after.get(field))}"
        )
    kind, name = op_args["kind"], str(op_args["name"]).strip()
    if op == "add_line":
        return f"added {kind} line: {name} (amount not stated)"
    if op == "remove_line":
        return f"removed {kind} line: {name}"
    field = op_args["field"]
    old_index = _line_indexes(before, kind, name)[0]
    new_index = _line_indexes(after, kind, name)[0]
    old_line, new_line = before[kind][old_index], after[kind][new_index]
    if field == "amount":
        old = f"{_display(old_line.get('amount'))} {_display(old_line.get('unit'))}".replace(" not stated", "")
        new = f"{_display(new_line.get('amount'))} {new_line.get('unit') or ''}".strip()
    else:
        old, new = _display(old_line.get(field)), _display(new_line.get(field))
    return f"changed {kind} {name} {field}: {old} -> {new}"


def is_noop(before: dict, after: dict, op_args: dict) -> bool:
    """True when the op requested a state the draft already had.

    Semantic comparison of the targeted field only — ``apply`` refreshes
    ``missing_fields`` bookkeeping, so a plain ``before == after`` never
    fires. A no-op request must not echo "changed X -> X" nor write an
    ops_log entry. add/remove_line always change the draft.
    """
    op = op_args.get("op")
    if op == "set_header":
        field = op_args.get("field")
        return _display(before.get(field)) == _display(after.get(field))
    if op == "update_line":
        kind, name = op_args.get("kind"), _text(op_args.get("name"))
        field = op_args.get("field")
        old_idx = _line_indexes(before, kind or "", name)
        new_idx = _line_indexes(after, kind or "", name)
        if not old_idx or not new_idx:
            return False
        old, new = before[kind][old_idx[0]], after[kind][new_idx[0]]
        if field == "amount":
            return (old.get("amount"), old.get("unit")) == (
                new.get("amount"), new.get("unit")
            )
        return old.get(field) == new.get(field)
    return False


def make_log_entry(
    before: dict,
    after: dict,
    op_args: dict,
    *,
    at: str,
) -> dict:
    """Short structured record persisted on the draft row by the tool."""
    entry = {
        "at": at,
        "op": op_args["op"],
        "change": change_line(before, after, op_args),
    }
    for key in ("kind", "name", "field", "value"):
        if op_args.get(key) is not None:
            entry[key] = op_args[key]
    return entry


def _finite(value) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def validation_blockers(spec: dict) -> list[str]:
    """Validate CURRENT create values, not only extraction metadata."""
    blockers = []
    if not _text(spec.get("name")):
        blockers.append("recipe name is missing")
    batch = _finite(spec.get("batch_size_l"))
    if batch is None or batch < 0.5 or batch > RANGES["batch_size_l"][1]:
        blockers.append("batch size must be between 0.5 and 1000 L")
    named_fermentables = [
        line for line in (spec.get("fermentables") or [])
        if _text(line.get("name"))
    ]
    if not named_fermentables:
        blockers.append("at least one fermentable is required")

    header_ranges = {
        "boil_time_min": "boil_time_min", "efficiency_pct": "efficiency_pct",
        "og": "og", "fg": "fg", "ibu": "ibu", "srm": "srm", "abv": "abv",
    }
    for field, range_key in header_ranges.items():
        value = spec.get(field)
        if value is None:
            continue
        number = _finite(value)
        low, high = RANGES[range_key]
        if number is None or not low <= number <= high:
            blockers.append(f"{field} must be a finite number between {low} and {high}")

    for kind in KINDS:
        for index, line in enumerate(spec.get(kind) or [], 1):
            name = _text(line.get("name"))
            if not name:
                continue  # build_payload ignores empty editor rows too
            amount = line.get("amount")
            if amount is not None:
                number = _finite(amount)
                low, high = RANGES["amount"]
                if number is None or not low <= number <= high:
                    blockers.append(f"{kind} {name} amount must be between {low} and {high}")
                expected_unit = {"hops": "g", "fermentables": "kg"}.get(kind)
                if expected_unit and str(line.get("unit") or "").lower() != expected_unit:
                    blockers.append(f"{kind} {name} amount must use {expected_unit}")
                elif not line.get("unit"):
                    blockers.append(f"{kind} {name} amount needs a unit")
            for field, range_key in (("time", "duration_min"), ("alpha", "alpha")):
                value = line.get(field)
                if value is None:
                    continue
                number = _finite(value)
                low, high = RANGES[range_key]
                if number is None or not low <= number <= high:
                    blockers.append(
                        f"{kind} {name} {field} must be between {low} and {high}"
                    )
    blockers.extend(
        str(message) for message in (spec.get("missing_fields") or [])
        if "out of range" in str(message) or "not a number" in str(message)
    )
    # Stable de-duplication keeps UI blocker lists readable.
    return list(dict.fromkeys(blockers))


def validatable(spec: dict) -> bool:
    return not validation_blockers(spec)


def render_draft_summary(spec: dict) -> str:
    """Compact draft header + ingredient lines for tools and import context."""
    header = [f"draft: {_display(spec.get('name'))}"]
    for label, field, suffix in (
        ("style", "style", ""), ("type", "type", ""),
        ("batch", "batch_size_l", " L"), ("boil", "boil_time_min", " min"),
        ("efficiency", "efficiency_pct", "%"),
    ):
        if spec.get(field) is not None:
            header.append(f"{label} {_display(spec[field])}{suffix}")
    lines = [" | ".join(header)]
    for kind in KINDS:
        for line in spec.get(kind) or []:
            amount = _display(line.get("amount"))
            unit = line.get("unit") or ""
            details = []
            if line.get("use"):
                details.append(f"use {line['use']}")
            if line.get("time") is not None:
                details.append(
                    f"time {_display(line['time'])} {line.get('time_unit') or ''}".rstrip()
                )
            if line.get("alpha") is not None:
                details.append(f"alpha {_display(line['alpha'])}")
            if line.get("form"):
                details.append(f"form {line['form']}")
            if line.get("lab"):
                details.append(f"lab {line['lab']}")
            suffix = f"; {'; '.join(details)}" if details else ""
            lines.append(
                f"- {kind}: {line.get('name')} — {amount} {unit}".rstrip() + suffix
            )
    return "\n".join(lines)
