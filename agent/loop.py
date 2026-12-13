"""Bounded tool loop (PERSONAL_DATA_PLAN.md §9.2).

    messages = system + history + public context + personal context
    for step in range(max_tool_steps):
        response = llm.bind_tools(TOOL_SCHEMAS).invoke(messages)
        if no tool calls: break
        execute personal-read tools (plus active local-draft edits in import
        mode); append their outputs as ToolMessages
    final answer = LoopResult.final_text when the loop produced one (no-tool
        call response, reused verbatim), else a fresh stream over the
        finished message list (rag.stream_messages)

- Tool support is detected, not assumed (agent/capabilities): a model
  without `tools` runs the plain prompt path (prefetch-only), with a
  visible UI warning.
- `agent.tools: on|auto|off` — `on` forces the tool path even when the
  probe is unknown (user override); `off` never binds tools.
- Two consecutive steps containing an invalid call degrade the session to
  prefetch-only (the caller shows a one-line caption).
- Tool outputs are wrapped as untrusted user data; tool errors are text.
  Remote data is read-only by construction. The sole write exception is a
  validated edit to the server-selected active local draft; no draft id is
  exposed in the model schema and no remote-write tool exists.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from langchain_core.messages import ToolMessage

from agent import capabilities, tools
from config import brewfather_settings, load_config
from personal import db
from personal.render import wrap_user_data
from rag import text_of as rag_text_of


@dataclass
class LoopResult:
    """Everything the caller needs to stream the final answer."""

    messages: list                      # finished message list to stream from
    events: list[str] = field(default_factory=list)  # UI status lines
    degraded: bool = False              # tools disabled after invalid calls
    tools_used: bool = False
    changes: list[str] = field(default_factory=list)  # applied local-draft echoes
    final_text: str | None = None       # set when the loop already produced the answer
    docs: list | None = None            # refreshed retrieval docs after a draft change


def _tools_config(cfg: dict) -> tuple[str, int]:
    agent = cfg.get("agent") or {}
    mode = str(agent.get("tools", "auto") or "auto").lower()
    max_steps = int(agent.get("max_tool_steps", 3) or 3)
    return mode, max(1, max_steps)


def tools_active(model: str, cfg: dict | None = None) -> bool:
    """True when the tool path may run (integration + DB + model support)."""
    cfg = cfg or load_config()
    mode, _ = _tools_config(cfg)
    if mode == "off":
        return False
    if not brewfather_settings(cfg)["enabled"]:
        return False
    try:
        with db.connect(cfg.get("user_db")) as conn:
            conn.execute("SELECT 1")  # the DB must exist; chat never creates one
    except FileNotFoundError:
        return False
    support = capabilities.supports_tools(model, cfg)
    if mode == "on":
        return True  # explicit user override forces the path
    return support is True  # auto: unknown/older Ollama -> prefetch-only


def run(
    question: str,
    history: list[tuple[str, str]] | None,
    docs,
    model: str | None,
    temperature: float | None,
    personal_text: str | None,
    already_degraded: bool = False,
    cfg: dict | None = None,
    draft_id: int | None = None,
    extra_rules: str | None = None,
    recipe_text: str | None = None,
    refresh=None,
) -> LoopResult:
    """Prepare messages, run the bounded tool loop, return the result.

    The caller uses `result.final_text` when set (the loop's no-tool-call
    response, already the finished answer — see the note in run()); only
    then does it fall back to streaming `result.messages`
    (rag.stream_messages). Tool steps never stream (plan §9.2).

    ``refresh`` (import mode): a no-argument callback invoked after the loop
    applies a draft change and BEFORE the next generation. It returns
    ``(personal_text, docs)`` rebuilt from the UPDATED draft — the applied
    edit must be visible to the generation that answers it, and the sources
    panel must match what the model saw. Returning None keeps the previous
    context (refresh failure degrades, never breaks the turn).
    """
    cfg = cfg or load_config()
    mode, max_steps = _tools_config(cfg)
    messages = _build(
        question, history, docs, model, personal_text,
        extra_rules=extra_rules, recipe_text=recipe_text,
    )
    result = LoopResult(messages=messages)
    db_path = cfg.get("user_db")  # config-resolved; tests pass a temp path

    if already_degraded:
        result.events.append(
            "tools disabled for this session after repeated invalid calls — "
            "answering from the provided context"
        )
        return result
    if personal_text is None and mode != "on":
        # No personal context in this answer: nothing for tools to add.
        return result
    if not tools_active(model or cfg["model"], cfg):
        # off/disabled is deterministic: never probe Ollama just to skip tools.
        if mode != "off" and brewfather_settings(cfg)["enabled"]:
            support = capabilities.supports_tools(model or cfg["model"], cfg)
            if support is False:
                result.events.append(
                    "this model does not advertise tool support — tools are "
                    "off; synced data still answers the common questions"
                )
        return result

    llm = _get_llm(model, temperature)
    tool_schemas = tools.TOOL_SCHEMAS if draft_id is not None else tools.READ_TOOL_SCHEMAS
    invalid_streak = 0
    for _step in range(max_steps):
        response = llm.bind_tools(tool_schemas).invoke(messages)
        calls = list(getattr(response, "tool_calls", None) or [])
        if not calls:
            # The bound-tools invoke already produced the final answer.
            # Reusing it is mandatory: a second generation over a message
            # list that ends with a finished assistant turn is a CONTINUATION
            # request, not a fresh answer — models degenerate into the
            # canonical refusal echo or phantom "applied changes" (observed
            # 2026-12-07 with qwen2.5:7b, qwen3.5:9b, mistral:7b).
            messages.append(response)
            result.final_text = rag_text_of(getattr(response, "content", ""))
            return result
        result.tools_used = True
        messages.append(response)
        step_valid = True
        changes_at_step_start = len(result.changes)
        for call in calls:
            name = call.get("name", "")
            output = tools.execute(
                name, call.get("args"), db_path=db_path, draft_id=draft_id
            )
            if output.lstrip().startswith("<user_data>\nerror:"):
                step_valid = False
            result.events.append(f"used tool: {name}")
            change = tools.applied_change(output)
            if change:
                result.changes.append(change)
                result.events.append(f"draft change: {change}")
            messages.append(ToolMessage(
                content=output, tool_call_id=call.get("id") or name, name=name,
            ))
        invalid_streak = invalid_streak + 1 if not step_valid else 0
        if invalid_streak >= 2:
            result.degraded = True
            result.events.append(
                "tools disabled for this session after repeated invalid calls"
            )
            return result
        if refresh is not None and len(result.changes) > changes_at_step_start:
            # The draft changed mid-turn: rebuild the human turn from the
            # updated draft (import context + style pin) before the next
            # generation answers it. Otherwise the final answer reviews the
            # PRE-edit draft and cites the pre-edit style guideline.
            fresh = refresh()
            if fresh is not None:
                fresh_personal, fresh_docs = fresh
                _replace_human_context(
                    messages, question, fresh_docs, fresh_personal, recipe_text
                )
                result.docs = fresh_docs
                result.events.append("context refreshed after draft change")
    # Steps exhausted: the final stream happens without bound tools, so the
    # model answers from what it gathered instead of calling more tools.
    result.events.append(
        f"stopped after {max_steps} tool steps — answering from what was gathered"
    )
    return result


def _replace_human_context(
    messages: list, question: str, docs, personal_text: str | None,
    recipe_text: str | None,
) -> None:
    """Rebuild the context-bearing human turn in place.

    The LAST HumanMessage carries wrapped data + retrieved context + question
    (see rag._build_messages); history and ToolMessages stay untouched, so
    the tool exchange remains intact for the next generation.
    """
    from langchain_core.messages import HumanMessage
    from rag import format_context, human_turn_content

    index = max(
        i for i, message in enumerate(messages)
        if isinstance(message, HumanMessage)
    )
    messages[index] = HumanMessage(content=human_turn_content(
        question, format_context(docs),
        personal_text=personal_text, recipe_text=recipe_text,
    ))


def _build(
    question, history, docs, model, personal_text,
    extra_rules=None, recipe_text=None,
) -> list:
    from rag import _build_messages
    return _build_messages(
        question, history, docs, model=model,
        personal_text=personal_text, extra_rules=extra_rules,
        recipe_text=recipe_text,
    )


def _get_llm(model, temperature):
    from rag import get_llm
    return get_llm(model, temperature)
