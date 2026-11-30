"""Brew Assistant — Streamlit chat UI.

Run: streamlit run app.py
"""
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

    # ---------- New question ----------
    if prompt := st.chat_input("Ask about beer styles, hops, malts, yeasts…"):
        st.session_state.messages.append({"role": "user", "content": prompt})
        with st.chat_message("user"):
            st.markdown(prompt)

        history = [
            (m["role"], m["content"]) for m in st.session_state.messages[:-1]
        ]
        # Deterministic paste trigger (plan §13): a pasted recipe gets
        # extraction + proposal instead of a free-form answer; nothing
        # is saved or created from chat. Each branch opens its own ONE
        # assistant container — _answer_question opens its own, and a
        # second nesting here drew two avatars per answer.
        if import_tab.looks_like_recipe(prompt):
            with st.chat_message("assistant"):
                prev_model = last_model_of(st.session_state.messages)
                if prev_model and prev_model != model:
                    st.caption(
                        f"⚠️ switched from {prev_model} to {model} — history above was"
                        f" generated by {prev_model}"
                    )
                proposal = import_tab.chat_proposal(prompt, cfg)
                st.session_state.messages.append(
                    {
                        "role": "assistant", "content": proposal,
                        "sources": [], "scope": scope, "model": model,
                        "temperature": float(temperature), "refused": False,
                        "personal_records": [], "personal_caption": None,
                    }
                )
        else:
            _answer_question(
                cfg, model, temperature, top_k, scope, show_sources,
                prompt, history,
            )


def _answer_question(cfg, model, temperature, top_k, scope, show_sources,
                     prompt, history) -> None:
    with st.chat_message("assistant"):
        prev_model = last_model_of(st.session_state.messages)
        if prev_model and prev_model != model:
            st.caption(
                f"⚠️ switched from {prev_model} to {model} — history above was"
                f" generated by {prev_model}"
            )
        # Deterministic prefetch BEFORE retrieval: personal context, when
        # present, takes its own prompt slice — so the public top_k drops
        # to personal_top_k_cut and the combined prompt still fits num_ctx
        # (PERSONAL_DATA_PLAN.md §9.1). With the integration disabled or
        # no matching intent, build() returns None and the chat path is
        # exactly today's.
        personal_ctx = prefetch.build(prompt, history)
        effective_k = top_k
        if personal_ctx:
            cut = int((cfg.get("agent") or {}).get("personal_top_k_cut", 4))
            effective_k = min(top_k, cut)
        retrieval_query = rag.expand_query(prompt, history)
        docs = rag.retrieve(retrieval_query, k=effective_k, types=scope)
        sources = rag.docs_to_sources(docs)
        from_disambiguation = (
            rag.disambiguation_reply(prompt, docs) is not None
        )
        personal_text = personal_ctx.text if personal_ctx else None
        # A pending imported draft follows the conversation as personal
        # context (plan §13) — unless prefetch already supplied data.
        pending = st.session_state.get("pending_import")
        if pending and not personal_text:
            from personal.plan import render_plan
            from personal.render import wrap_user_data
            personal_text = wrap_user_data(
                "a recipe draft the user imported (not created yet):\n"
                + render_plan(pending["spec"])
            )
        sent_turns = rag.history_turn_count(
            history, prompt, model=model, docs=docs,
            personal_text=personal_text,
        )

        # Bounded tool loop (read-only tools; plan §9.2): the tools run
        # inside a status line, then only the final answer streams.
        already_degraded = bool(st.session_state.get("tools_degraded"))
        result = agent_loop.run(
            prompt, history, docs, model, temperature, personal_text,
            already_degraded=already_degraded,
        )
        if result.events:
            with st.status("checking your inventory…"):
                for event in result.events:
                    st.write(event)
        if result.degraded:
            st.session_state.tools_degraded = True
        answer = st.write_stream(
            rag.stream_messages(result.messages, model, temperature)
        )
        t = float(temperature)
        history_caption = f"history: {sent_turns} of {len(history)} turns"
        if from_disambiguation:
            st.caption(
                f"several styles match — pick one for the full details · {history_caption}"
            )
        else:
            st.caption(f"model: {model} · T={t:g} · {history_caption}")
        if personal_ctx and personal_ctx.caption:
            # 'your Brewfather data · synced 23 min ago · 3 recipes, 7 items'
            # (+ stale warning past warn_after_minutes, plan §9.4)
            st.caption(personal_ctx.caption)
        # A refusal means the retrieved chunks did not contain the answer,
        # so showing them would be misleading — render nothing but the text.
        refused = rag.is_refusal(answer)
        if show_sources and not refused:
            render_sources(sources, scope)

    st.session_state.messages.append(
        {
            "role": "assistant", "content": answer, "sources": sources,
            "scope": scope, "model": model, "temperature": float(temperature),
            "refused": refused,
            "personal_records": personal_ctx.records if personal_ctx else [],
            "personal_caption": personal_ctx.caption if personal_ctx else None,
        }
    )


if __name__ == "__main__":
    main()
