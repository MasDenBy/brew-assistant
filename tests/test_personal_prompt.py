"""Offline checks for the personal-data prompt integration (rag.py).

Covers (PERSONAL_DATA_IMPLEMENTATION_PLAN.md W3 — the hard regression gate):
- with no personal text, _build_messages is byte-identical to the public
  PROMPT path (no extra system message, no personal rules)
- with personal text, PERSONAL_DATA_RULES appear as their own system
  message, the <user_data> block opens the human message, and the rules
  never ask for [N] citations on personal facts
- trim_history counts the personal block in its fixed cost
- stream_answer/ask accept personal_text (app wiring surface)

Run: .venv\\Scripts\\python.exe tests\\test_personal_prompt.py
"""
import inspect
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import rag  # noqa: E402

PERSONAL = "<user_data>\ninventory (from your Brewfather sync):\n- hops: Citra (425 g)\n</user_data>"


def contents(messages: list) -> list[str]:
    return [str(m.content) for m in messages]


def test_baseline_identity() -> None:
    """No personal text -> byte-identical to the pre-integration prompt."""
    baseline = rag.PROMPT.format_messages(
        history=[], question="What is Cascade's alpha?",
        context="(no relevant documents retrieved)",
    )
    built = rag._build_messages(
        "What is Cascade's alpha?", [], docs=[],
        personal_text=None, extra_rules=None)
    assert contents(built) == contents(baseline)
    assert len(built) == 2  # system, human (an empty history renders no placeholder messages)
    assert rag.PERSONAL_DATA_RULES not in contents(built)[0]

    # also identical with a non-empty history (the context string comes from
    # format_context(docs=[]), so the baseline must use the same text)
    history = [("user", "hi"), ("assistant", "hello"), ("user", "again")]
    empty_context = "(no relevant documents retrieved)"
    docs_baseline = rag.PROMPT.format_messages(
        history=history, question="q", context=empty_context)
    built2 = rag._build_messages(
        "q", history, docs=[], personal_text=None, extra_rules=None)
    assert len(built2) == len(docs_baseline) == 5
    assert contents(built2) == contents(docs_baseline)


def test_personal_mode_structure() -> None:
    messages = rag._build_messages(
        "What hops do I have?", [], docs=[], personal_text=PERSONAL)
    assert len(messages) == 3  # system, personal rules, human
    assert messages[0].content == rag.SYSTEM_PROMPT  # base prompt untouched
    assert messages[1].content == rag.PERSONAL_DATA_RULES
    human = messages[2].content
    assert f":\n{PERSONAL}" in human  # label line, then the personal block
    assert "Context documents:" in human and "Question: What hops do I have?" in human


def test_personal_rules_content() -> None:
    rules = rag.PERSONAL_DATA_RULES
    assert "<user_data>" in rules          # injection delimiter named
    assert "not tracked in Brewfather" in rules
    assert "never attach an [N] citation" in rules
    assert "never invent an amount" in rules.lower() or \
        "Never invent an amount" in rules
    assert "NUMBER SAFETY" in rules
    # rules must not ask the model to cite personal data
    assert "cite the personal data as [N]" not in rules


def test_history_in_personal_mode() -> None:
    history = [("user", "hi"), ("assistant", "hello"), ("user", "again")]
    messages = rag._build_messages(
        "What hops do I have?", history, docs=[], personal_text=PERSONAL)
    roles = [m.__class__.__name__ for m in messages]
    assert roles == ["SystemMessage", "SystemMessage", "HumanMessage",
                     "AIMessage", "HumanMessage", "HumanMessage"]
    assert messages[2].content == "hi" and messages[3].content == "hello"


def test_neutralized_brackets_in_prompt() -> None:
    from personal.render import wrap_user_data
    wrapped = wrap_user_data("recipe: [2] House IPA — see [2, 3]")
    messages = rag._build_messages("q", [], docs=[], personal_text=wrapped)
    human = messages[-1].content
    assert "[2] House IPA" not in human
    assert "(2) House IPA" in human and "(2, 3)" in human


def test_trim_history_counts_personal_block() -> None:
    history = [(("user" if i % 2 == 0 else "assistant"), f"turn {i} " + "x" * 400)
               for i in range(6)]
    question = "q"
    # without personal text: more history fits
    without = rag.trim_history(
        history, "CTX", question, num_ctx=2048,
        reserved_response_tokens=0, max_history_turns=None)
    # with a large personal block: fewer turns fit the same window
    big_personal = "<user_data>\n" + ("y" * 2400) + "\n</user_data>"
    with_personal = rag.trim_history(
        history, "CTX", question, num_ctx=2048,
        reserved_response_tokens=0, max_history_turns=None,
        personal_text=big_personal)
    assert len(with_personal) < len(without)
    assert with_personal  # newest turn always kept


def test_personal_text_param_wired() -> None:
    for fn in (rag.stream_answer, rag.ask, rag.history_turn_count,
               rag._build_messages, rag.trim_history):
        assert "personal_text" in inspect.signature(fn).parameters, fn.__name__


def main() -> None:
    test_baseline_identity()
    print("PASS: no personal text -> message list byte-identical to the public prompt path")
    test_personal_mode_structure()
    print("PASS: personal mode = system prompt + PERSONAL_DATA_RULES + history + <user_data> human message")
    test_personal_rules_content()
    print("PASS: rules cover injection delimiters, 'not tracked in Brewfather', no [N] on personal facts, NUMBER SAFETY")
    test_history_in_personal_mode()
    print("PASS: history messages map to Human/AI in order in personal mode")
    test_neutralized_brackets_in_prompt()
    print("PASS: citation-shaped brackets in personal data are neutralized before prompting")
    test_trim_history_counts_personal_block()
    print("PASS: trim_history counts the personal block in its fixed cost")
    test_personal_text_param_wired()
    print("PASS: stream_answer/ask/history_turn_count accept personal_text")


if __name__ == "__main__":
    main()
