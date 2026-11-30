"""Offline checks for pasted-recipe detection (plan §11.1, W5).

A message is a recipe when it is long enough AND carries several recipe
signals (ingredient amounts with units, OG/FG/IBU/ABV, process words).
Deterministic; no model. A normal brewing question never triggers intake.

Run: .venv\\Scripts\\python.exe tests\\test_recipe_detection.py
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from personal.prefetch import looks_like_recipe  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "recipes"


def test_fixtures_trigger() -> None:
    for name in ("figgy_winter_aler.txt", "club_night_no_name.txt"):
        text = (FIXTURES / name).read_text(encoding="utf-8")
        assert looks_like_recipe(text), name


def test_normal_questions_do_not_trigger() -> None:
    questions = [
        "Tell me about American Light Lager.",
        "What hops do I have?",
        "Which yeasts might be good for a saison?",
        "I'm planning a 19 L batch with 4 kg pale malt. Mash at 65, boil 60 "
        "min, ferment at 18 C. How many packs of S-04 do I need?",
        "Do I have enough Citra for my House IPA?",
        "",
    ]
    for question in questions:
        assert not looks_like_recipe(question), question


def test_signal_thresholds() -> None:
    # too short -> never
    assert not looks_like_recipe("OG 1.071; mash at 66 C; boil 90 min")
    # long but only one signal family -> no
    long_talk = (
        "I love hoppy beers. Mash conversations about brewing at home are "
        "great; boiling and fermenting and packaging are fun to discuss. "
        "Sparge talk is underrated, pitching yeast is exciting, and "
        "knockout discussions keep me up at night. " * 3
    )
    assert not looks_like_recipe(long_talk)
    # long + >= 2 signal families -> yes
    recipe_ish = (
        "Here is my plan for the weekend brew. Use 4 kg pale malt and "
        "100 g Cascade. Mash at 65 C for 60 min, sparge, then boil for "
        "60 min. Ferment at 18 C for a week, then package. "
        "OG should be about 1.050 and I want a clean finish."
    )
    assert looks_like_recipe(recipe_ish)


def main() -> None:
    test_fixtures_trigger()
    print("PASS: both synthetic recipe fixtures trigger intake")
    test_normal_questions_do_not_trigger()
    print("PASS: normal brewing questions (incl. long planning questions) do not trigger")
    test_signal_thresholds()
    print("PASS: length + multi-signal thresholds respected")


if __name__ == "__main__":
    main()
