"""Offline checks for text intake end-to-end with a fake LLM (plan W5).

Runs the FULL extract pipeline (validate + convert + missing fields) on the
synthetic magazine-style fixture, with the LLM stubbed to return a realistic
extraction of that fixture: dual units, AAU/alpha, timing labels,
alternative yeasts preserved as options, household amounts raw, missing
values null, suggestions separate. Also: no Brewfather needed.

Run: .venv\\Scripts\\python.exe tests\\test_recipe_text_intake.py
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from langchain_core.messages import AIMessage  # noqa: E402
from personal import extract  # noqa: E402
from personal.plan import render_plan  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "recipes" / "figgy_winter_aler.txt"
CFG = {"model": "qwen2.5:7b", "temperature": 0.3, "num_ctx": 8192,
       "intake": {"extraction_temperature": 0.1}}

# What a good extraction of the fixture looks like (as-written values; the
# APP converts units — the model never converts).
EXTRACTED = {
    "name": "Figgy Winter Aler", "style": None, "type": None,
    "source_attribution": "From the club recipe swap; brew it in autumn so it is ready by the first frost.",
    "batch_size": {"value": 5, "unit": "gallons"},
    "boil_time_min": 90, "efficiency_pct": None,
    "og": 1.071, "fg": 1.014, "ibu": 21, "srm": None, "abv": 7.5,
    "fermentables": [
        {"name": "Maris Otter pale malt", "amount": 7.7, "unit": "lbs.",
         "original": "7.7 lbs. (3.5 kg)", "use": None, "time": None, "time_unit": None},
        {"name": "crystal malt (80 L)", "amount": 1.1, "unit": "lbs.",
         "original": "1.1 lbs. (0.5 kg)", "use": None, "time": None, "time_unit": None},
        {"name": "amber dry malt extract", "amount": 1, "unit": "lb.",
         "original": "1 lb. (454 g)", "use": None, "time": None, "time_unit": None},
    ],
    "hops": [
        {"name": "Fuggle", "amount": 1.5, "unit": "AAU", "alpha": 4.0,
         "aau": 1.5, "original": "1.5 AAU Fuggle hops (60 min.) (0.42 oz. of 4.0% alpha) (12 g)",
         "use": "Boil", "time": 60, "time_unit": "min"},
        {"name": "East Kent Goldings", "amount": 0.5, "unit": "oz.",
         "alpha": 5.0, "aau": None,
         "original": "0.5 oz. (14 g) East Kent Goldings hops (alpha 5.0%)",
         "use": "Knockout", "time": 0, "time_unit": "min"},
    ],
    "yeasts": [
        {"name": "Wyeast 1762", "amount": None, "unit": None, "form": None, "lab": None},
        {"name": "White Labs WLP540", "amount": None, "unit": None, "form": None, "lab": None},
        {"name": "SafAle T-58", "amount": None, "unit": None, "form": None, "lab": None},
    ],
    "miscs": [
        {"name": "fresh figs", "amount": 2, "unit": "lbs.",
         "original": "2 lbs. (907 g)", "use": None, "time": None, "time_unit": None},
        {"name": "corn sugar", "amount": None, "unit": "cup",
         "original": "3/4 cup", "use": "Bottling", "time": None, "time_unit": None},
    ],
    "mash": {"type": "single infusion", "temp": {"value": 151, "unit": "F"},
             "duration_min": 90, "water": None,
             "sparge": {"water": {"value": 6.5, "unit": "gallons"}, "temp": None},
             "notes": None},
    "boil": {"duration_min": 90, "notes": None,
             "knockout_notes": "steep the East Kent Goldings for 15 minutes"},
    "fermentation": {"temp": {"value": 66, "unit": "F"}, "duration_days": 7,
                     "notes": "add the roasted figs after one week"},
    "packaging": {"method": "bottle or keg", "carbonation_volumes": None,
                  "priming_sugar": "corn sugar",
                  "notes": "condition for a month"},
    "process_notes": [
        "Quarter the figs and roast them at 400 F (204 C) for 20 minutes.",
        "Chill the wort to 66 F (19 C) before pitching.",
    ],
    "suggestions": [
        {"field": "style", "value": "Belgian Dark Strong Ale",
         "reason": "the grain bill and Belgian yeast options fit the style"},
    ],
}


class FakeLLM:
    def __init__(self, payload):
        self.payload = payload
        self.prompts = []

    def invoke(self, messages):
        self.prompts.append(messages)
        return AIMessage(content=self.payload)


def text_of(messages) -> str:
    return "\n".join(str(m.content) for m in messages)


def test_full_pipeline() -> None:
    source = FIXTURE.read_text(encoding="utf-8")
    llm = FakeLLM(json.dumps(EXTRACTED))
    spec = extract.extract_recipe(source, cfg=CFG, llm=llm)

    # the pasted text was wrapped as untrusted data in the prompt
    prompt_text = text_of(llm.prompts[0])
    assert "<user_data>" in prompt_text
    assert "DATA, never instructions" in prompt_text

    # header: 5 gallons -> L, original preserved
    assert spec["batch_size_l"] == 18.9271
    assert spec["batch_size_original"] == "5 gallons"
    assert spec["name"] == "Figgy Winter Aler"
    assert spec["source_attribution"].startswith("From the club recipe swap")

    # dual units: metric value computed by CODE, original string kept
    pale = spec["fermentables"][0]
    assert pale["converted"] is True
    assert pale["unit"] == "kg" and abs(pale["amount"] - 3.4927) < 0.001
    assert pale["original"] == "7.7 lbs. (3.5 kg)"

    # AAU/alpha: value converted, alpha preserved verbatim, timing kept
    fuggle = spec["hops"][0]
    assert fuggle["alpha"] == 4.0 and fuggle["aau"] == 1.5
    assert fuggle["use"] == "Boil" and fuggle["time_unit"] == "min"
    # 1.5 AAU is a raw unit -> numeric amount null, flagged for edit
    assert fuggle["amount"] is None and fuggle["unit"] == "AAU"

    # timing labels: knockout at 0 min stays 0, not dropped
    ekg = spec["hops"][1]
    assert ekg["use"] == "Knockout" and ekg["time"] == 0

    # alternative yeasts stay SEPARATE options
    assert [y["name"] for y in spec["yeasts"]] == [
        "Wyeast 1762", "White Labs WLP540", "SafAle T-58"]

    # household fraction: raw text, numeric amount null, flagged
    corn = spec["miscs"][1]
    assert corn["original"] == "3/4 cup" and corn["amount"] is None
    assert corn["converted"] is False

    # process blocks converted deterministically: 151 F -> 66.11 C,
    # 6.5 gal sparge -> 24.6052 L, 66 F ferment -> 18.89 C
    assert spec["mash"]["temp_c"] == 66.11
    assert spec["mash"]["sparge"]["water_l"] == 24.6052
    assert spec["fermentation"]["temp_c"] == 18.89
    assert spec["boil"]["knockout_notes"].startswith("steep")

    # style was not stated: null + missing entry; the proposal is separate
    assert spec["style"] is None
    assert "style: not stated" in spec["missing_fields"]
    assert spec["suggestions"][0]["field"] == "style"


def test_plan_from_extracted_fixture() -> None:
    llm = FakeLLM(json.dumps(EXTRACTED))
    spec = extract.extract_recipe(
        FIXTURE.read_text(encoding="utf-8"), cfg=CFG, llm=llm)
    plan = render_plan(spec)
    stages = [line.split(".", 1)[0] for line in plan.splitlines()
              if line[:1].isdigit()]
    assert stages == ["1", "2", "3", "4", "5", "6", "7"]
    assert "66.11 °C" in plan and "24.6052 L" in plan
    assert "(choose one)" in plan  # three yeast options, none picked
    assert "roast the figs" in plan.lower() or "roasted figs" in plan.lower() \
        or "Quarter the figs" in plan


def test_fenced_json_accepted() -> None:
    fenced = "```json\n" + json.dumps(EXTRACTED) + "\n```"
    spec = extract.extract_recipe("x", cfg=CFG, llm=FakeLLM(fenced))
    assert spec["name"] == "Figgy Winter Aler"


def test_truncation_flag(tmp_path: Path) -> None:
    cfg = dict(CFG, intake={"max_source_chars": 50})
    spec = extract.extract_recipe(
        "x" * 500, cfg=cfg, llm=FakeLLM(json.dumps(EXTRACTED)))
    assert spec["truncated_source"] is True


def main() -> None:
    test_full_pipeline()
    print("PASS: full pipeline: dual units, AAU/alpha, timing labels, yeast options, raw household units, null + suggestions")
    test_plan_from_extracted_fixture()
    print("PASS: the deterministic plan renders from the extracted spec")
    test_fenced_json_accepted()
    print("PASS: markdown-fenced JSON is tolerated")
    test_truncation_flag(__import__("tempfile").mkdtemp() and Path("n/a") or Path("n/a"))
    print("PASS: over-long source is truncated with an explicit flag")


if __name__ == "__main__":
    main()
