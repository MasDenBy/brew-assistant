"""Offline tests for import-only prompt rules and default byte identity.

Run: .venv\\Scripts\\python.exe tests\test_import_prompt.py
"""
import inspect
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import rag  # noqa: E402
from agent import loop  # noqa: E402

PERSONAL = "<user_data>\nlocal draft\n</user_data>"


def contents(messages: list) -> list[str]:
    return [str(message.content) for message in messages]


def test_none_extra_rules_byte_identity() -> None:
    for personal in (None, PERSONAL):
        baseline = rag._build_messages("q", [], docs=[], personal_text=personal)
        explicit = rag._build_messages(
            "q", [], docs=[], personal_text=personal, extra_rules=None,
        )
        assert contents(explicit) == contents(baseline)


def test_import_rules_system_message_structure() -> None:
    messages = rag._build_messages(
        "review this", [], docs=[], personal_text=PERSONAL,
        extra_rules=rag.IMPORT_MODE_RULES,
    )
    assert [type(message).__name__ for message in messages] == [
        "SystemMessage", "SystemMessage", "SystemMessage", "HumanMessage",
    ]
    assert messages[0].content == rag.SYSTEM_PROMPT
    assert messages[1].content == rag.PERSONAL_DATA_RULES
    assert messages[2].content == rag.IMPORT_MODE_RULES
    assert PERSONAL in messages[-1].content


def test_extra_rules_without_personal_text_preserve_human_template() -> None:
    baseline = rag.PROMPT.format_messages(
        history=[], question="q", context="(no relevant documents retrieved)",
    )
    messages = rag._build_messages(
        "q", [], docs=[], extra_rules=rag.IMPORT_MODE_RULES,
    )
    assert len(messages) == 3
    assert messages[1].content == rag.IMPORT_MODE_RULES
    assert messages[-1].content == baseline[-1].content
    assert not any(message.content == rag.PERSONAL_DATA_RULES for message in messages)


def test_import_rules_cover_edit_and_write_safety() -> None:
    rules = rag.IMPORT_MODE_RULES
    assert "CURRENT user" in rules
    assert "edit_draft" in rules and "echo each applied" in rules
    assert "Quote coverage verbatim" in rules
    assert "retrieved substitution documents" in rules
    assert "cannot perform it" in rules
    assert "not tracked in" in rules and "NUMBER SAFETY" in rules


def test_history_budget_counts_extra_rules() -> None:
    history = [("user" if index % 2 == 0 else "assistant", "x" * 400 + str(index))
               for index in range(6)]
    without = rag.trim_history(history, "CTX", "q", 2048, reserved_response_tokens=0)
    with_rules = rag.trim_history(
        history, "CTX", "q", 2048, reserved_response_tokens=0,
        personal_text=PERSONAL, extra_rules=rag.IMPORT_MODE_RULES,
    )
    assert len(with_rules) < len(without)
    assert with_rules


def test_loop_and_public_signatures_accept_extra_rules() -> None:
    for function in (
        rag.stream_answer, rag.ask, rag.history_turn_count,
        rag._build_messages, rag.trim_history, loop.run,
    ):
        assert "extra_rules" in inspect.signature(function).parameters, function.__name__
    cfg = {
        "integrations": {"brewfather": {"enabled": False}},
        "models": {"m:1": {"supports_tools": False}},
    }
    result = loop.run(
        "q", [], docs=[], model="m:1", temperature=None,
        personal_text=PERSONAL, cfg=cfg, extra_rules=rag.IMPORT_MODE_RULES,
    )
    assert any(message.content == rag.IMPORT_MODE_RULES for message in result.messages)


def main() -> None:
    tests = [
        test_none_extra_rules_byte_identity,
        test_import_rules_system_message_structure,
        test_extra_rules_without_personal_text_preserve_human_template,
        test_import_rules_cover_edit_and_write_safety,
        test_history_budget_counts_extra_rules,
        test_loop_and_public_signatures_accept_extra_rules,
    ]
    for test in tests:
        test()
        print(f"PASS: {test.__name__}")
    print(f"ALL {len(tests)} PASSED")


if __name__ == "__main__":
    main()
