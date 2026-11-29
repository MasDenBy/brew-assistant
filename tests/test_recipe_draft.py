"""Offline checks for the extraction draft pipeline (plan W5).

Covers: schema ranges (out-of-range -> null + missing entry, never
clamped), the one-repair-retry JSON loop, no gap-filling (proposals stay in
`suggestions`), missing values stay null, and draft status transitions in
the repository (draft -> validated -> created; a created draft is final).

Run: .venv\\Scripts\\python.exe tests\\test_recipe_draft.py
"""
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from langchain_core.messages import AIMessage  # noqa: E402
from personal import db, extract, repository  # noqa: E402

CFG = {"model": "qwen2.5:7b", "temperature": 0.3, "num_ctx": 8192,
       "intake": {"extraction_temperature": 0.1}}


class FakeLLM:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.prompts = []

    def invoke(self, messages):
        self.prompts.append(messages)
        return self.responses.pop(0)


GOOD = json.dumps({
    "name": "Test Ale", "style": None, "type": None,
    "source_attribution": None,
    "batch_size": {"value": 19, "unit": "L"},
    "boil_time_min": 60, "efficiency_pct": 72,
    "og": 1.050, "fg": 1.010, "ibu": 30, "srm": None, "abv": 5.2,
    "fermentables": [{"name": "Pale malt", "amount": 4.0, "unit": "kg"}],
    "hops": [], "yeasts": [{"name": "US-05", "amount": 1, "unit": "pkg"}],
    "miscs": [],
    "mash": {"type": None, "temp": None, "duration_min": 60,
             "water": None, "sparge": None, "notes": None},
    "boil": {"duration_min": 60, "notes": None, "knockout_notes": None},
    "fermentation": {"temp": None, "duration_days": None, "notes": None},
    "packaging": {"method": None, "carbonation_volumes": None,
                  "priming_sugar": None, "notes": None},
    "process_notes": [],
    "suggestions": [{"field": "style", "value": "American Pale Ale",
                     "reason": "hops and gravity fit the style"}],
})


def test_ranges() -> None:
    bad = json.dumps({
        "name": "Bad Numbers", "style": None, "type": None,
        "source_attribution": None,
        "batch_size": {"value": 5000, "unit": "L"},   # out of range
        "boil_time_min": 99999,                        # out of range
        "efficiency_pct": 250,                         # out of range
        "og": 1.9, "fg": 0.5, "ibu": 9999, "srm": None, "abv": None,
        "fermentables": [], "hops": [], "yeasts": [], "miscs": [],
        "mash": {"temp": {"value": 500, "unit": "C"}},  # out of range
        "boil": {}, "fermentation": {}, "packaging": {},
        "process_notes": [], "suggestions": [],
    })
    spec = extract.extract_recipe("text", cfg=CFG, llm=FakeLLM(AIMessage(content=bad)))
    assert spec["batch_size_l"] is None        # never clamped
    assert spec["boil_time_min"] is None
    assert spec["efficiency_pct"] is None
    assert spec["og"] is None and spec["fg"] is None and spec["ibu"] is None
    assert spec["mash"]["temp_c"] is None
    missing = " ".join(spec["missing_fields"])
    assert "out of range" in missing
    # name survived; the bad numbers did not
    assert spec["name"] == "Bad Numbers"


def test_repair_retry() -> None:
    # first response is garbage, the repair call returns valid JSON
    llm = FakeLLM(AIMessage(content="I cannot do that"),
                  AIMessage(content=GOOD))
    spec = extract.extract_recipe("text", cfg=CFG, llm=llm)
    assert spec["name"] == "Test Ale"
    assert len(llm.prompts) == 2  # exactly one repair retry
    repair_prompt = llm.prompts[1][-1].content
    assert "not usable" in repair_prompt or "JSON" in repair_prompt

    # both responses garbage -> ExtractError, no partial draft
    stubborn = FakeLLM(AIMessage(content="nope"), AIMessage(content="still nope"))
    try:
        extract.extract_recipe("text", cfg=CFG, llm=stubborn)
    except extract.ExtractError as exc:
        assert "repair" in str(exc).lower()
    else:
        raise AssertionError("expected ExtractError")
    assert len(stubborn.prompts) == 2


def test_no_gap_fill() -> None:
    spec = extract.extract_recipe("text", cfg=CFG, llm=FakeLLM(AIMessage(content=GOOD)))
    # style stays null; the proposal lives in suggestions, requiring the
    # user's explicit acceptance (plan §11.1)
    assert spec["style"] is None
    assert spec["suggestions"] == [
        {"field": "style", "value": "American Pale Ale",
         "reason": "hops and gravity fit the style"}]
    assert "style: not stated" in spec["missing_fields"]


def test_draft_status_transitions(tmp: Path) -> None:
    path = tmp / "brew.db"
    spec = extract.extract_recipe("text", cfg=CFG, llm=FakeLLM(AIMessage(content=GOOD)))
    with db.connect(path, create=True) as conn:
        db.init_db(conn)
        draft_id = repository.create_draft(
            conn, source_kind="paste", source_ref=None, source_text="text",
            spec=spec, status="draft")
        repository.update_draft(conn, draft_id, status="validated", spec=spec)
        # create is recorded through status + brewfather_id; re-confirming
        # (update after created) is the W6 no-op guard at the UI layer
        repository.update_draft(conn, draft_id, status="created",
                                brewfather_id="bf_123")
        draft = repository.get_draft(conn, draft_id)
        assert draft["status"] == "created"
        assert draft["brewfather_id"] == "bf_123"
        assert draft["source_text"] == "text"  # raw text preserved with the draft
        # a second confirm attempt must not produce a second draft row:
        # the UI checks status; here the store simply has exactly one row
        repository.update_draft(conn, draft_id, status="created",
                                brewfather_id="bf_123")
        assert conn.execute("SELECT COUNT(*) FROM recipe_drafts").fetchone()[0] == 1
        # unknown status values are rejected
        try:
            repository.update_draft(conn, draft_id, status="bogus")
        except ValueError:
            pass
        else:
            raise AssertionError("expected ValueError for unknown status")


def main() -> None:
    test_ranges()
    print("PASS: schema ranges -> null + missing entry, never clamped")
    test_repair_retry()
    print("PASS: JSON repair retry exactly once; hard failure -> ExtractError")
    test_no_gap_fill()
    print("PASS: no gap-filling; proposals stay in suggestions")
    with tempfile.TemporaryDirectory() as t:
        test_draft_status_transitions(Path(t))
    print("PASS: draft status transitions with source text preserved")


if __name__ == "__main__":
    main()
