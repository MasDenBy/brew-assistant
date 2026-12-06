"""Offline checks for deterministic conversational-import intent detection.

Run: .venv\\Scripts\\python.exe tests\\test_import_intent.py
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from personal import prefetch  # noqa: E402


def test_explicit_import_asks() -> None:
    asks = (
        "import this", "please import this recipe", "add this recipe",
        "make a draft", "draft this", "start a draft", "what do I need",
        "check my stock", "can I brew this", "help me brew this",
        "I want to brew this",
    )
    for text in asks:
        assert prefetch.import_ask(text), text


def test_case_and_punctuation() -> None:
    assert prefetch.import_ask("  ImPoRt ThIs!!! ")
    assert prefetch.import_ask("CHECK-MY-STOCK?")
    assert prefetch.import_ask("Can I brew this?")
    assert prefetch.import_ask("make—a—draft")


def test_discussion_and_empty_are_not_imports() -> None:
    for text in (
        "What do you think about this recipe?",
        "Which yeast should I use?",
        "Create this recipe in Brewfather",
        "this is important to me",
        "the importer is not relevant",
        "", "   ", None,
    ):
        assert not prefetch.import_ask(text), text


def test_overlaps_stay_deterministic_without_changing_classify() -> None:
    # App routing resolves these overlaps using recipe detection + active draft.
    assert prefetch.import_ask("add this recipe to Brewfather")
    assert prefetch.classify("add this recipe to Brewfather") == "create"
    assert prefetch.import_ask("check my stock")
    assert prefetch.classify("check my stock") == "stock_check"
    assert not prefetch.import_ask("create this recipe in Brewfather")
    assert prefetch.classify("create this recipe in Brewfather") == "create"


def main() -> None:
    test_explicit_import_asks()
    print("PASS: every explicit import/stock/brew ask is detected")
    test_case_and_punctuation()
    print("PASS: mixed case, punctuation, and phrase token boundaries")
    test_discussion_and_empty_are_not_imports()
    print("PASS: discussion, create-only asks, empty text, and substrings do not trigger")
    test_overlaps_stay_deterministic_without_changing_classify()
    print("PASS: import/create/stock overlaps leave existing classification unchanged")


if __name__ == "__main__":
    main()
