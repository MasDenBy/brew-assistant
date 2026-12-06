"""Offline tests for pure, validated local draft edit operations.

Run: .venv\\Scripts\\python.exe tests\\test_draft_ops.py
"""
import copy
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from personal import draft_ops  # noqa: E402


def base_spec() -> dict:
    return {
        "name": "House IPA", "style": "American IPA", "type": "All Grain",
        "source_attribution": "Club notes", "batch_size_l": 19.0,
        "boil_time_min": 60.0, "efficiency_pct": 72.0,
        "og": 1.06, "fg": 1.012,
        "fermentables": [{"name": "Pale Ale", "amount": 5.0, "unit": "kg",
                          "original": "11 lb", "converted": True,
                          "use": "Mash", "time": 60.0, "time_unit": "min"}],
        "hops": [{"name": "Cascade", "amount": 50.0, "unit": "g",
                  "original": "50 g", "converted": True, "use": "Boil",
                  "time": 60.0, "time_unit": "min", "alpha": 6.0}],
        "yeasts": [{"name": "US-05", "amount": 1.0, "unit": "pkg",
                    "original": None, "converted": False,
                    "form": "Dry", "lab": "Fermentis"}],
        "miscs": [{"name": "Irish Moss", "amount": 1.0, "unit": "tsp",
                   "original": None, "converted": False, "use": "Boil",
                   "time": 10.0, "time_unit": "min"}],
        "boil": {"duration_min": 60.0, "notes": "Keep the stated notes"},
        "process_notes": ["Oxygenate as stated"],
        "suggestions": [{"field": "style", "value": "IPA", "reason": "source"}],
        "missing_fields": ["style: not stated"],
    }


def ok(spec: dict, **args) -> dict:
    updated, error = draft_ops.apply(spec, args)
    assert error is None, error
    assert updated is not spec
    return updated


def fails_without_mutation(spec: dict, **args) -> str:
    original = copy.deepcopy(spec)
    updated, error = draft_ops.apply(spec, args)
    assert error and error.startswith("error:"), (args, error)
    assert spec == original
    assert updated == original
    assert updated is not spec
    return error


def test_set_header_fields_and_boundaries() -> None:
    spec = base_spec()
    for field, value in (
        ("name", "New name"), ("style", "American IPA"),
        ("type", "All Grain"), ("source_attribution", "Magazine"),
    ):
        spec = ok(spec, op="set_header", field=field, value=value)
        assert spec[field] == value
    for field, low, high in (
        ("batch_size_l", 0.5, 1000),
        ("boil_time_min", 0, 600),
        ("efficiency_pct", 0, 100),
    ):
        for boundary in (low, high):
            updated = ok(spec, op="set_header", field=field, value=str(boundary))
            assert updated[field] == float(boundary)
    updated = ok(spec, op="set_header", field="boil_time_min", value="75")
    assert updated["boil"]["duration_min"] == 75.0  # plan/payload do not drift
    updated = ok(updated, op="set_header", field="efficiency_pct", value="")
    assert updated["efficiency_pct"] is None
    updated = ok(updated, op="set_header", field="name", value="")
    assert updated["name"] is None and "name: not stated" in updated["missing_fields"]


def test_numeric_validation_and_resolved_missing_errors() -> None:
    spec = base_spec()
    spec["missing_fields"] = ["batch_size_l: out of range (0)", "batch_size_l: not stated"]
    updated = ok(spec, op="set_header", field="batch_size_l", value="20")
    assert not any(m.startswith("batch_size_l:") for m in updated["missing_fields"])
    for field, value in (
        ("batch_size_l", "0.49"), ("batch_size_l", "1001"),
        ("boil_time_min", "601"), ("efficiency_pct", "nan"),
        ("efficiency_pct", "inf"), ("efficiency_pct", "garbage"),
        ("efficiency_pct", True), ("efficiency_pct", [72]),
    ):
        fails_without_mutation(spec, op="set_header", field=field, value=value)


def test_operation_shape_errors() -> None:
    spec = base_spec()
    fails_without_mutation(spec, op="unknown")
    fails_without_mutation(spec, op="add_line", kind="malts", name="Pale")
    fails_without_mutation(spec, op="add_line", kind="hops", name="")
    fails_without_mutation(spec, op="add_line", kind="hops", name="hops")
    fails_without_mutation(spec, op="set_header", field="og", value="1.05")
    fails_without_mutation(spec, op="set_header", field="name")
    fails_without_mutation(spec, op="update_line", kind="hops", name="Cascade", field="amount")
    fails_without_mutation(spec, op="remove_line", kind="hops")
    fails_without_mutation(spec, op="add_line", kind="hops", name="Citra", extra="x")
    updated, error = draft_ops.apply([], {"op": "add_line"})
    assert error and updated == {}
    updated, error = draft_ops.apply(spec, [])
    assert error and updated == spec


def test_add_line_all_kinds_duplicates_and_kind_isolation() -> None:
    spec = base_spec()
    expected_fields = {
        "fermentables": {"use", "time", "time_unit"},
        "hops": {"use", "time", "time_unit", "alpha"},
        "yeasts": {"form", "lab"},
        "miscs": {"use", "time", "time_unit"},
    }
    for kind in draft_ops.KINDS:
        name = f"New {kind}"
        updated = ok(spec, op="add_line", kind=kind, name=name)
        line = updated[kind][-1]
        assert line["name"] == name and line["amount"] is None
        assert line["converted"] is False
        assert expected_fields[kind] <= set(line)
        fails_without_mutation(updated, op="add_line", kind=kind, name=name.upper())
    # The same normalized ingredient name is legal in another kind.
    updated = ok(spec, op="add_line", kind="miscs", name="Cascade")
    assert updated["miscs"][-1]["name"] == "Cascade"


def test_missing_and_ambiguous_targets_list_current_names() -> None:
    spec = base_spec()
    error = fails_without_mutation(spec, op="remove_line", kind="hops", name="Citra")
    assert "Cascade" in error and "current lines" in error
    spec["hops"].append(copy.deepcopy(spec["hops"][0]))
    error = fails_without_mutation(spec, op="update_line", kind="hops",
                                   name="Cascade", field="alpha", value="7")
    assert "multiple" in error


def test_update_line_field_compatibility_and_text_fields() -> None:
    spec = base_spec()
    cases = (
        ("fermentables", "Pale Ale", "use", "Mash"),
        ("fermentables", "Pale Ale", "time", "45"),
        ("fermentables", "Pale Ale", "time_unit", "minutes"),
        ("fermentables", "Pale Ale", "original", "11 lb"),
        ("hops", "Cascade", "use", "Whirlpool"),
        ("hops", "Cascade", "time", "10"),
        ("hops", "Cascade", "time_unit", "min"),
        ("hops", "Cascade", "alpha", "7.5"),
        ("hops", "Cascade", "original", "2 oz"),
        ("yeasts", "US-05", "form", "Liquid"),
        ("yeasts", "US-05", "lab", "Fermentis"),
        ("yeasts", "US-05", "original", "1 pkg"),
        ("miscs", "Irish Moss", "use", "Boil"),
        ("miscs", "Irish Moss", "time", "15"),
        ("miscs", "Irish Moss", "time_unit", "min"),
        ("miscs", "Irish Moss", "original", "1 tsp"),
    )
    for kind, name, field, value in cases:
        updated = ok(spec, op="update_line", kind=kind, name=name, field=field, value=value)
        assert updated[kind][0][field] is not None
    fails_without_mutation(spec, op="update_line", kind="hops", name="Cascade",
                           field="form", value="Dry")
    fails_without_mutation(spec, op="update_line", kind="yeasts", name="US-05",
                           field="alpha", value="10")
    fails_without_mutation(spec, op="update_line", kind="hops", name="Cascade",
                           field="time", value="10081")
    fails_without_mutation(spec, op="update_line", kind="hops", name="Cascade",
                           field="alpha", value="nan")


def test_kind_specific_amount_conversion() -> None:
    spec = base_spec()
    for raw, expected in (("100 g", 100.0), ("200 g", 200.0), ("0.5 kg", 500.0)):
        updated = ok(spec, op="update_line", kind="hops", name="Cascade",
                     field="amount", value=raw)
        assert updated["hops"][0]["amount"] == expected
        assert updated["hops"][0]["unit"] == "g"
        assert updated["hops"][0]["original"] == raw
    updated = ok(spec, op="update_line", kind="hops", name="Cascade",
                 field="amount", value="0.42 oz")
    assert updated["hops"][0]["amount"] == 11.91
    updated = ok(spec, op="update_line", kind="fermentables", name="Pale Ale",
                 field="amount", value="50 g")
    assert updated["fermentables"][0]["amount"] == 0.05
    assert updated["fermentables"][0]["unit"] == "kg"
    updated = ok(spec, op="update_line", kind="fermentables", name="Pale Ale",
                 field="amount", value="7.7 lb")
    assert updated["fermentables"][0]["amount"] == 3.4927
    updated = ok(spec, op="update_line", kind="yeasts", name="US-05",
                 field="amount", value="2 pkg")
    assert updated["yeasts"][0]["amount"] == 2.0
    assert updated["yeasts"][0]["unit"] == "pkg"
    updated = ok(spec, op="update_line", kind="miscs", name="Irish Moss",
                 field="amount", value="500 ml")
    assert updated["miscs"][0]["amount"] == 0.5
    assert updated["miscs"][0]["unit"] == "L"


def test_amount_unit_edit_semantics_and_failures() -> None:
    spec = base_spec()
    updated = ok(spec, op="update_line", kind="hops", name="Cascade",
                 field="amount", value="100")
    assert updated["hops"][0]["amount"] == 100.0
    updated = ok(updated, op="update_line", kind="hops", name="Cascade",
                 field="unit", value="oz")
    assert updated["hops"][0]["amount"] == 2834.95
    assert updated["hops"][0]["unit"] == "g"
    assert updated["hops"][0]["original"] == "100.0 oz"
    updated = ok(updated, op="update_line", kind="hops", name="Cascade",
                 field="amount", value="")
    assert updated["hops"][0]["amount"] is None
    updated = ok(updated, op="update_line", kind="hops", name="Cascade",
                 field="unit", value="")
    assert updated["hops"][0]["unit"] is None
    fails_without_mutation(updated, op="update_line", kind="hops", name="Cascade",
                           field="amount", value="100")  # no unit available
    fails_without_mutation(spec, op="update_line", kind="hops", name="Cascade",
                           field="amount", value="3 cups")
    fails_without_mutation(spec, op="update_line", kind="hops", name="Cascade",
                           field="amount", value="1 pkg")
    fails_without_mutation(spec, op="update_line", kind="fermentables", name="Pale Ale",
                           field="amount", value="5 L")
    fails_without_mutation(spec, op="update_line", kind="hops", name="Cascade",
                           field="amount", value={"value": 100})


def test_sequential_add_amount_use_and_log_order() -> None:
    spec = base_spec()
    log = []
    operations = [
        {"op": "add_line", "kind": "hops", "name": "Citra"},
        {"op": "update_line", "kind": "hops", "name": "Citra",
         "field": "amount", "value": "100 g"},
        {"op": "update_line", "kind": "hops", "name": "Citra",
         "field": "use", "value": "Dry Hop"},
    ]
    for index, args in enumerate(operations):
        before = spec
        spec, error = draft_ops.apply(spec, args)
        assert error is None
        log.append(draft_ops.make_log_entry(before, spec, args, at=f"t{index}"))
    assert spec["hops"][-1]["amount"] == 100.0
    assert spec["hops"][-1]["use"] == "Dry Hop"
    assert [entry["at"] for entry in log] == ["t0", "t1", "t2"]
    assert log[0]["change"] == "added hops line: Citra (amount not stated)"
    assert "100 g" in log[1]["change"]
    before_failure = copy.deepcopy(spec)
    _, error = draft_ops.apply(spec, operations[1] | {"name": "Missing"})
    assert error
    assert spec == before_failure and len(log) == 3  # no failure log entry


def test_remove_line_and_validity() -> None:
    spec = base_spec()
    for kind, name in (
        ("hops", "Cascade"), ("yeasts", "US-05"),
        ("miscs", "Irish Moss"), ("fermentables", "Pale Ale"),
    ):
        spec = ok(spec, op="remove_line", kind=kind, name=name)
        assert not spec[kind]
    assert not draft_ops.validatable(spec)
    assert "at least one fermentable is required" in draft_ops.validation_blockers(spec)
    assert "yeasts: none extracted" in spec["missing_fields"]


def test_preservation_summary_and_change_echo() -> None:
    spec = base_spec()
    updated = ok(spec, op="update_line", kind="hops", name="Cascade",
                 field="amount", value="100 g")
    assert updated["process_notes"] == spec["process_notes"]
    assert updated["suggestions"] == spec["suggestions"]
    assert updated["boil"]["notes"] == spec["boil"]["notes"]
    echo = draft_ops.change_line(spec, updated, {
        "op": "update_line", "kind": "hops", "name": "Cascade",
        "field": "amount", "value": "100 g",
    })
    assert echo == "changed hops Cascade amount: 50 g -> 100 g"
    summary = draft_ops.render_draft_summary(updated)
    assert "House IPA" in summary and "Cascade" in summary and "100 g" in summary
    assert "Oxygenate" not in summary  # deterministic plan is a separate block


def main() -> None:
    tests = [
        test_set_header_fields_and_boundaries,
        test_numeric_validation_and_resolved_missing_errors,
        test_operation_shape_errors,
        test_add_line_all_kinds_duplicates_and_kind_isolation,
        test_missing_and_ambiguous_targets_list_current_names,
        test_update_line_field_compatibility_and_text_fields,
        test_kind_specific_amount_conversion,
        test_amount_unit_edit_semantics_and_failures,
        test_sequential_add_amount_use_and_log_order,
        test_remove_line_and_validity,
        test_preservation_summary_and_change_echo,
    ]
    for test in tests:
        test()
        print(f"PASS: {test.__name__}")
    print(f"ALL {len(tests)} PASSED")


if __name__ == "__main__":
    main()
