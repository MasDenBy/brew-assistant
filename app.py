"""Brew Assistant — Streamlit chat UI.

Run: streamlit run app.py
"""
import json
import subprocess
import sys
from pathlib import Path

import requests
import streamlit as st

import personal.prefetch as prefetch
import rag
import ui.import_tab as import_tab
from agent import capabilities, loop as agent_loop
from config import load_config, model_settings
from personal import db, import_context, render
from ui import chat_import
from ui import personal as ui_personal

OLLAMA_TAGS_URL = "http://localhost:11434/api/tags"
INGEST_SCRIPT = Path(__file__).resolve().parent / "ingest.py"


def list_ollama_models() -> list[str]:
    """Model names from the Ollama server; empty list if unreachable."""
    try:
        resp = requests.get(OLLAMA_TAGS_URL, timeout=3)
        resp.raise_for_status()
        return sorted(m["name"] for m in resp.json().get("models", []))
    except Exception:
        return []


def model_choices(installed: list[str], cfg: dict) -> list[str]:
    """Dropdown candidates, in order.

    With `models:` in config.yaml: its keys first (pulled before unpulled, both
    in config order — the row order is the user's shortlist), then any other
    installed models. Unpulled candidates stay visible so selecting one
    surfaces Ollama's clear error instead of silently hiding it. The default
    (`model:`) is always present for selection.

    Without `models:` this is the previous behavior: every installed model,
    config default inserted first.
    """
    listed = list(cfg.get("models") or {})
    if not listed:
        names = list(installed)
        if cfg["model"] not in names:
            names.insert(0, cfg["model"])
        return names
    pulled = [name for name in listed if name in installed]
    missing = [name for name in listed if name not in installed]
    others = sorted(name for name in installed if name not in listed)
    names = pulled + missing + others
    if cfg["model"] not in names:
        names.insert(0, cfg["model"])
    return names


def last_model_of(messages: list[dict]) -> str | None:
    """Model that generated the most recent assistant message (or None)."""
    return next(
        (
            m.get("model")
            for m in reversed(messages)
            if m["role"] == "assistant" and m.get("model")
        ),
        None,
    )


def render_sources(sources: list[dict], scope: list[str] | None = None) -> None:
    """Render retrieved chunks for one answer.

    Entries are numbered to match the [N] inline citations: docs are numbered
    1..k by retrieval order, exactly like format_context() numbers the
    prompt's context blocks.
    """
    if scope:
        st.caption("searched: " + ", ".join(scope))
    st.caption("Retrieved sources — numbers match the [N] citations above")
    for i, s in enumerate(sources, 1):
        label = s["type"] + (f", {s['guideline']} guideline" if s.get("guideline") else "")
        with st.expander(f"{i}. ({label}) {s['title']} — {s['source']}"):
            st.markdown(s["content"])


def main() -> None:
    st.set_page_config(page_title="Brew Assistant", page_icon="🍺", layout="wide")
    st.title("🍺 Brew Assistant")
    st.caption("Local RAG over brewing styles & ingredients — answers cite their sources.")

    cfg = load_config()

    # ---------- Sidebar ----------
    with st.sidebar:
        st.header("Settings")

        models = list_ollama_models()
        names = model_choices(models, cfg)
        model = st.selectbox(
            "Ollama model",
            names,
            index=names.index(cfg["model"]),
            format_func=lambda n: n if n in models else f"{n} (not installed)",
        )
        if cfg.get("models"):
            pulled = [n for n in cfg["models"] if n in models]
            st.caption(
                f"{len(pulled)}/{len(cfg['models'])} candidates pulled into Ollama"
            )

        # Keyed per model: switching models recreates the widget, so the slider
        # re-defaults from that model's settings (per-model override > global).
        temperature = st.slider(
            "Temperature", 0.0, 1.0,
            float(model_settings(cfg, model)["temperature"]), 0.05,
            key=f"temperature_slider_{model}",
            help="Lower = more deterministic; defaults follow the model's config.yaml override",
        )
        top_k = st.slider(
            "Top-K documents", 1, 8, int(cfg["top_k"]),
            help="How many chunks to retrieve per question",
        )
        counts = rag.type_counts()
        scope_options = rag.scope_options()
        if scope_options:
            scope = st.multiselect(
                "Search scope",
                scope_options,
                default=scope_options,
                format_func=lambda t: (
                    f"{rag.TYPE_LABELS.get(t, t.replace('_', ' ').title())} "
                    f"({counts.get(t, 0)})"
                ),
                help="Only retrieve these document types. Leave empty to search everything.",
            )
        else:
            scope = []
            st.caption("Search scope: run ingestion to enable type filtering.")
        show_sources = st.toggle("Show sources", value=True)

        # Model tool support: detected, not assumed (plan §9.2). A model
        # without `tools` still answers — from prefetch, without follow-ups.
        tool_support = capabilities.supports_tools(model, cfg)
        if tool_support is True:
            st.caption("tools · detected via Ollama")
        elif tool_support is False:
            st.warning(
                "this model does not advertise tool support — tools are "
                "off; synced data still answers the common questions"
            )
        else:
            st.caption("tools · unknown (Ollama probe failed) — running without tools")

        st.divider()
        if st.button("🔄 Re-ingest data", use_container_width=True):
            with st.spinner("Re-ingesting documents into ChromaDB..."):
                # Run ingest in a SUBPROCESS: it deletes and re-creates the
                # collection, and doing that in-process would invalidate the
                # app's cached chroma handles mid-session (stale-collection
                # errors, 'RustBindingsAPI' has no attribute 'bindings').
                result = subprocess.run(
                    [sys.executable, str(INGEST_SCRIPT)],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                rag.reset_caches()  # drop stale store + type counts
            if result.returncode != 0:
                st.error(
                    "Re-ingest failed: "
                    + (result.stderr.strip() or result.stdout.strip()[-400:])
                )
            else:
                lines = [ln for ln in result.stdout.splitlines() if ln.strip()]
                last_line = lines[-1] if lines else "done"
                st.success(f"Re-ingested: {last_line}")

        if st.button("🗑️ Clear chat", use_container_width=True):
            st.session_state.messages = []
            for key in (
                "import_draft_id", "import_source", "discussed_recipe",
                "create_preview", "tools_degraded",
            ):
                st.session_state.pop(key, None)
            st.rerun()

        ui_personal.render_sidebar(cfg)

        st.caption(
            f"Embedding: {cfg['embedding_model']} · ChromaDB: {cfg['chroma_dir'].name}/"
            f" · num_ctx: {int(model_settings(cfg, model)['num_ctx'])}"
        )

    # ---------- Views: chat + Import recipe (plan §13) ----------
    # st.pills instead of st.tabs so code can switch views ("Review draft"
    # jumps to the Import view with the text preloaded).
    view = st.pills(
        "View", ("Chat", "Import recipe"),
        default=st.session_state.get("view", "Chat"),
        key="view_pills",
    )
    if view != st.session_state.get("view"):
        st.session_state.view = view
    if "messages" not in st.session_state:
        st.session_state.messages = []

    if view == "Import recipe":
        import_tab.render(cfg, model)
        return

    _render_chat(cfg, model, temperature, top_k, scope, show_sources)


def _render_chat(cfg, model, temperature, top_k, scope, show_sources) -> None:
    for msg in st.session_state.messages:
        with st.chat_message(msg["role"]):
            st.markdown(msg["content"])
            if msg["role"] == "assistant":
                if msg.get("model"):
                    t = msg.get("temperature")
                    t_part = f" · T={t:g}" if isinstance(t, (int, float)) else ""
                    st.caption(f"model: {msg['model']}{t_part}")
                if msg.get("personal_caption"):
                    st.caption(msg["personal_caption"])
                if show_sources and msg.get("sources") and not msg.get("refused"):
                    render_sources(msg["sources"], msg.get("scope"))
                if show_sources and msg.get("personal_records"):
                    ui_personal.render_personal_panel(msg["personal_records"])

    if prompt := st.chat_input("Ask about beer styles, hops, malts, yeasts…"):
        st.session_state.messages.append({"role": "user", "content": prompt})
        with st.chat_message("user"):
            st.markdown(prompt)
        history = [
            (m["role"], m["content"]) for m in st.session_state.messages[:-1]
        ]
        _route_prompt(
            cfg, model, temperature, top_k, scope, show_sources, prompt, history,
        )

    # Unlike a button nested in `if chat_input`, this preview survives the
    # checkbox/button rerun. Any subsequent non-create turn invalidates it.
    if st.session_state.get("create_preview"):
        with st.chat_message("assistant"):
            chat_import.render_create_preview(cfg)


def _session_draft(cfg: dict):
    draft_id = st.session_state.get("import_draft_id")
    if draft_id is None:
        return None
    try:
        with db.connect(cfg.get("user_db")) as conn:
            from personal import repository
            row = repository.get_draft(conn, draft_id)
    except FileNotFoundError:
        row = None
    if row is None:
        st.session_state.pop("import_draft_id", None)
        st.session_state.pop("import_source", None)
    return row


def _import_enabled(cfg: dict) -> bool:
    """Use the same centralized §8 gate as context rendering/tests."""
    try:
        with db.connect(cfg.get("user_db")) as conn:
            active, _ = import_context.import_mode_active(cfg, conn)
    except FileNotFoundError:
        active, _ = import_context.import_mode_active(cfg, None)
    return active


def _deterministic_answer(cfg, scope, model, temperature, text: str) -> None:
    with st.chat_message("assistant"):
        st.markdown(text)
    st.session_state.messages.append({
        "role": "assistant", "content": text, "sources": [], "scope": scope,
        "model": model, "temperature": float(temperature), "refused": False,
        "personal_records": [], "personal_caption": None,
    })


def _route_prompt(cfg, model, temperature, top_k, scope, show_sources,
                  prompt, history) -> None:
    draft = _session_draft(cfg)
    turn = chat_import.route(prompt, draft, _import_enabled(cfg))
    if turn != "create":
        st.session_state.pop("create_preview", None)

    if turn == "import_start":
        try:
            with st.spinner("Extracting the recipe into a local draft…"):
                draft_id, ctx = chat_import.import_start(
                    prompt, cfg, model=model,
                )
        except Exception as exc:  # extraction failure: no draft, no canned review
            _deterministic_answer(
                cfg, scope, model, temperature,
                f"I could not extract a draft ({type(exc).__name__}: {exc}). "
                "Nothing was saved. You can correct the text or ask me to discuss it.",
            )
            return
        st.session_state.import_draft_id = draft_id
        st.session_state.import_source = prompt
        st.session_state.pop("discussed_recipe", None)
        with db.connect(cfg.get("user_db")) as conn:
            from personal import repository
            row = repository.get_draft(conn, draft_id)
        prefix = import_context.draft_reply_prefix(
            json.loads(row["spec_json"]) if row else {}
        )
        _answer_question(
            cfg, model, temperature, top_k, scope, show_sources, prompt, history,
            import_ctx=ctx,
            model_prompt=chat_import.IMPORT_REVIEW_REQUEST,
            retrieval_query_override=prompt,
            prefix=prefix,
        )
        return

    if turn == "discussion":
        chat_import.remember_discussion(st.session_state, prompt)
        _answer_question(
            cfg, model, temperature, top_k, scope, show_sources, prompt, history,
            recipe_source=prompt,
            model_prompt=chat_import.compact_recipe_request(prompt),
            retrieval_query_override=prompt,
        )
        return

    if turn in ("create", "create_no_draft"):
        st.session_state.pop("discussed_recipe", None)
        st.session_state.pop("create_preview", None)
        prepared = chat_import.prepare_create(
            cfg, draft["id"] if turn == "create" and draft is not None else None,
        )
        if prepared.preview:
            st.session_state.create_preview = prepared.preview
        _deterministic_answer(cfg, scope, model, temperature, prepared.message)
        return

    if turn == "import_conversation":
        with db.connect(cfg.get("user_db")) as conn:
            ctx = import_context.build(cfg, conn, draft["id"])
        _answer_question(
            cfg, model, temperature, top_k, scope, show_sources,
            prompt, history, import_ctx=ctx,
        )
        return

    discussed = chat_import.take_discussed_recipe(
        st.session_state, prompt,
        personal_intent=prefetch.classify(prompt) is not None,
    )
    _answer_question(
        cfg, model, temperature, top_k, scope, show_sources, prompt, history,
        recipe_source=discussed,
    )


def _answer_question(
    cfg, model, temperature, top_k, scope, show_sources, prompt, history,
    import_ctx=None, recipe_source=None, model_prompt=None,
    retrieval_query_override=None, prefix=None,
) -> None:
    question = model_prompt or prompt
    with st.chat_message("assistant"):
        prev_model = last_model_of(st.session_state.messages)
        if prev_model and prev_model != model:
            st.caption(
                f"⚠️ switched from {prev_model} to {model} — history above was"
                f" generated by {prev_model}"
            )
        # Deterministic opener (e.g. the full saved import draft) is rendered
        # in code before the streamed model reply; the brewer verifies the
        # extraction first, then reads the model's review below it.
        if prefix:
            st.markdown(prefix)
        # Import context is authoritative and fresh. Discussion-only recipes
        # deliberately skip personal prefetch; ordinary turns keep today's path.
        personal_ctx = import_ctx or (
            None if recipe_source else prefetch.build(prompt, history, cfg=cfg)
        )
        effective_k = top_k
        if personal_ctx:
            cut = int((cfg.get("agent") or {}).get("personal_top_k_cut", 4))
            effective_k = min(top_k, cut)
        retrieval_query = retrieval_query_override or rag.expand_query(prompt, history)
        docs = rag.retrieve(retrieval_query, k=effective_k, types=scope)
        sources = rag.docs_to_sources(docs)
        from_disambiguation = (
            not import_ctx and not recipe_source
            and rag.disambiguation_reply(prompt, docs) is not None
        )
        personal_text = personal_ctx.text if personal_ctx else None
        recipe_text = render.wrap_user_data(recipe_source) if recipe_source else None
        extra_rules = (
            rag.IMPORT_MODE_RULES if import_ctx
            else chat_import.RECIPE_DISCUSSION_RULES if recipe_source
            else None
        )
        sent_turns = rag.history_turn_count(
            history, question, model=model, docs=docs,
            personal_text=personal_text, extra_rules=extra_rules,
            recipe_text=recipe_text,
        )

        if import_ctx and not agent_loop.tools_active(model, cfg):
            st.caption(chat_import.tools_off_hint())
        already_degraded = bool(st.session_state.get("tools_degraded"))
        result = agent_loop.run(
            question, history, docs, model, temperature, personal_text,
            already_degraded=already_degraded, cfg=cfg,
            draft_id=st.session_state.get("import_draft_id") if import_ctx else None,
            extra_rules=extra_rules, recipe_text=recipe_text,
        )
        if result.events:
            title = "working with your recipe and local data…" if import_ctx \
                else "checking your inventory…"
            with st.status(title):
                for event in result.events:
                    st.write(event)
        if result.degraded:
            st.session_state.tools_degraded = True
        if result.final_text is not None:
            # The tool loop already produced the finished answer (no tool
            # calls). Reuse it: a fresh generation over a message list that
            # ends with a completed assistant turn is a continuation request,
            # not a new answer (refusal echoes, phantom changes).
            answer = rag.finalize_answer(result.final_text)
            st.write(answer)
        else:
            answer = st.write_stream(
                rag.stream_messages(result.messages, model, temperature)
            )
        changes = ""
        if result.changes:
            changes = "**Applied draft changes:**\n" + "\n".join(
                f"- {change}" for change in result.changes
            )
            st.markdown(changes)
        t = float(temperature)
        history_caption = f"history: {sent_turns} of {len(history)} turns"
        if from_disambiguation:
            st.caption(
                f"several styles match — pick one for the full details · {history_caption}"
            )
        else:
            st.caption(f"model: {model} · T={t:g} · {history_caption}")
        if personal_ctx and personal_ctx.caption:
            st.caption(personal_ctx.caption)
        refused = rag.is_refusal(answer)
        if show_sources and not refused:
            render_sources(sources, scope)

    content = answer
    if changes:
        content = changes + "\n\n" + content
    if prefix:
        content = prefix + "\n\n" + content
    st.session_state.messages.append(
        {
            "role": "assistant", "content": content, "sources": sources,
            "scope": scope, "model": model, "temperature": float(temperature),
            "refused": refused,
            "personal_records": personal_ctx.records if personal_ctx else [],
            "personal_caption": personal_ctx.caption if personal_ctx else None,
        }
    )


if __name__ == "__main__":
    main()
