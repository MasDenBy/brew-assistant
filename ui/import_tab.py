"""Import recipe tab: paste -> extract -> review -> (W6) create (plan §11.2).

Works WITHOUT Brewfather: extraction, the deterministic plan, and local
drafts are all local. Stock check and create show the unconnected state
instead of pretending. Unmatched ingredients become an alias picker that
writes an alias ONLY on explicit confirm. No equipment field anywhere
(plan §3.2): the create payload (W6) omits it.
"""
from __future__ import annotations

import json

import pandas as pd
import streamlit as st

from config import brewfather_credentials, brewfather_settings
from personal import db, extract, repository, stock
from personal.extract import ExtractError, extract_recipe
from personal.prefetch import looks_like_recipe  # noqa: F401 (re-exported for app)
from personal.render import wrap_user_data

DRAFT_KINDS = ("fermentables", "hops", "yeasts", "miscs")
DRAFT_COLUMNS = ("name", "amount", "unit", "original", "converted")


def render(cfg: dict, model: str, chat_history=None) -> None:
    st.subheader("Import recipe")
    settings = brewfather_settings(cfg)

    # A chat-pasted proposal arrives here as session state; opening this
    # view IS the explicit review that creates the DB draft (§10.1.9).
    pending = st.session_state.get("pending_import")
    if pending and st.session_state.get("import_draft_id") is None:
        with db.connect() as conn:
            st.session_state.import_draft_id = repository.create_draft(
                conn, source_kind="paste", source_ref=None,
                source_text=pending["source"], spec=pending["spec"],
                status="draft",
            )
        st.session_state.pop("pending_import", None)

    source = st.text_area(
        "Paste a recipe as plain text (magazine/web style)",
        value=st.session_state.get("import_source", ""),
        key="import_source_area", height=260,
        help="BeerXML upload is deferred; pasted plain text is the MVP input.",
    )
    col_parse, col_reset = st.columns([1, 1])
    parse = col_parse.button(
        "🔍 Parse recipe", type="primary", use_container_width=True,
        disabled=not source.strip(),
    )
    if col_reset.button("Clear draft", use_container_width=True):
        _reset_draft()
        st.rerun()

    if parse:
        if looks_like_recipe(source) or st.session_state.get("force_parse"):
            _parse(cfg, model, source)
        else:
            st.warning(
                "This does not look like a recipe (no ingredient amounts, "
                "stats, or process steps found). Check the text, or parse "
                "anyway via the checkbox below."
            )
            st.session_state.force_parse = st.checkbox("Parse anyway")
        st.rerun()

    draft_id = st.session_state.get("import_draft_id")
    if draft_id is None:
        _draft_list()
        return

    with db.connect() as conn:
        draft = repository.get_draft(conn, draft_id)
    if draft is None:
        _reset_draft()
        return
    spec = json.loads(draft["spec_json"])

    st.divider()
    _missing_warnings(spec)
    spec = _header_form(spec)
    spec = _suggestion_form(spec)
    spec = _ingredient_tables(spec)
    _plan_panel(spec, draft)
    _stock_panel(cfg, settings, conn, spec)
    _save_draft(draft_id, spec)
    _create_section(settings, spec, draft)
    _draft_list()


# ------------------------------------------------------------ extraction ---

def _parse(cfg: dict, model: str, source: str) -> None:
    with st.spinner("Extracting the recipe (one local LLM call)..."):
        try:
            spec = extract.extract_recipe(source, cfg=cfg)
        except ExtractError as exc:
            st.error(
                f"Extraction failed: {exc}. The pasted text is kept below — "
                "nothing was saved."
            )
            return
        except Exception as exc:  # noqa: BLE001 — show, don't crash the app
            st.error(f"Extraction failed unexpectedly: {type(exc).__name__}: {exc}")
            return
    st.session_state.import_source = source
    with db.connect() as conn:
        draft_id = repository.create_draft(
            conn, source_kind="paste", source_ref=None, source_text=source,
            spec=spec, status="draft",
        )
    st.session_state.import_draft_id = draft_id


def _missing_warnings(spec: dict) -> None:
    if spec.get("truncated_source"):
        st.warning(
            "The pasted text was longer than intake.max_source_chars — it "
            "was truncated before extraction. Longer content was NOT read."
        )
    missing = spec.get("missing_fields") or []
    if missing:
        st.warning("Missing / not stated: " + "; ".join(missing))


def _header_form(spec: dict) -> dict:
    """Header fields — no equipment field (out of scope, plan §3.2)."""
    st.markdown("**Header**")
    col1, col2, col3 = st.columns(3)
    spec["name"] = col1.text_input("Name", value=spec.get("name") or "",
                                   placeholder="not stated").strip() or None
    spec["style"] = col2.text_input("Style", value=spec.get("style") or "",
                                    placeholder="not stated").strip() or None
    spec["type"] = col3.text_input("Type (All Grain, BIAB, …)",
                                   value=spec.get("type") or "").strip() or None
    col1, col2, col3, col4 = st.columns(4)
    spec["batch_size_l"] = col1.number_input(
        "Batch size (L)", min_value=0.0, step=0.1,
        value=spec.get("batch_size_l") or 0.0) or None
    spec["boil_time_min"] = col2.number_input(
        "Boil time (min)", min_value=0, step=5,
        value=int(spec.get("boil_time_min") or 0)) or None
    spec["efficiency_pct"] = col3.number_input(
        "Efficiency (%)", min_value=0.0, max_value=100.0, step=1.0,
        value=spec.get("efficiency_pct") or 0.0) or None
    spec["source_attribution"] = col4.text_input(
        "Source attribution", value=spec.get("source_attribution") or "").strip() or None
    return spec


def _suggestion_form(spec: dict) -> dict:
    """Proposals are accepted EXPLICITLY, one by one (plan §11.1)."""
    suggestions = spec.get("suggestions") or []
    if not suggestions:
        return spec
    st.markdown("**Suggestions from extraction** (apply explicitly)")
    accepted = []
    for i, suggestion in enumerate(suggestions):
        label = (f"Fill {suggestion['field']} with '{suggestion['value']}' — "
                 f"{suggestion['reason']}")
        if st.checkbox(label, key=f"suggestion_{i}_{suggestion['field']}"):
            accepted.append(suggestion)
    for suggestion in accepted:
        field = suggestion["field"]
        if field in spec and spec.get(field) is None:
            spec[field] = suggestion["value"]
        spec.setdefault("_applied_suggestions", []).append(suggestion)
    spec["suggestions"] = [s for s in suggestions if s not in accepted]
    return spec


def _ingredient_tables(spec: dict) -> dict:
    """st.data_editor tables; alternative yeasts stay separate rows."""
    st.markdown("**Ingredients**")
    for kind in DRAFT_KINDS:
        lines = spec.get(kind) or []
        rows = [{c: line.get(c) for c in DRAFT_COLUMNS} for line in lines]
        edited = st.data_editor(
            pd.DataFrame(rows, columns=DRAFT_COLUMNS),
            key=f"draft_{kind}", num_rows="dynamic", use_container_width=True,
            height=180 if rows else 80,
        )
        spec[kind] = [
            {**{c: row[c] for c in DRAFT_COLUMNS},
             **{k: v for k, v in line.items() if k not in DRAFT_COLUMNS}}
            for line, (_, row) in zip(lines, edited.iterrows())
        ] if rows else [
            {c: row[c] for c in DRAFT_COLUMNS}
            for _, row in edited.iterrows()
            if str(row.get("name") or "").strip()
        ]
    return spec


def _plan_panel(spec: dict, draft) -> None:
    from personal.plan import render_plan
    st.markdown("**Proposed process plan** (read-only, generated from the "
                "stated values)")
    st.code(render_plan(spec), language=None)


def _stock_panel(cfg, settings, conn, spec: dict) -> None:
    if not st.button("🧺 Check stock"):
        return
    if not settings["enabled"] or not settings_ok_inventory(conn):
        st.info("Brewfather not connected / no inventory synced.")
        return
    lines = stock.check_spec_stock(conn, spec)
    st.code(stock.render_coverage(lines), language=None)
    _alias_picker(conn, lines)


def settings_ok_inventory(conn) -> bool:
    return bool(repository.list_inventory(conn))


def _alias_picker(conn, lines: list) -> None:
    """Unmatched lines get a picker; an alias is written ONLY on confirm."""
    unmatched = [l for l in lines if l.status == stock.UNTRACKED
                 and l.required is not None]
    if not unmatched:
        return
    st.markdown("**Unmatched ingredients** — confirm a mapping to learn it")
    for i, line in enumerate(unmatched, 1):
        items = repository.list_inventory(conn, line.kind)
        if not items:
            st.caption(f"{line.name}: no {line.kind} tracked in Brewfather.")
            continue
        choice = st.selectbox(
            f"{line.name} ({line.kind}) matches:", [None] + [it["name"] for it in items],
            key=f"alias_{i}_{line.name}",
        )
        if choice and st.button(f"Use {choice} for {line.name}", key=f"alias_ok_{i}"):
            repository.add_alias(
                conn, line.kind, _norm(line.name), _norm(choice), source="confirmed")
            st.success(f"Learned: {line.name} -> {choice}")
            st.rerun()


def _norm(name: str) -> str:
    from personal.matching import normalize_name
    return normalize_name(name)


def _save_draft(draft_id: int, spec: dict) -> None:
    if st.button("💾 Save draft", use_container_width=True):
        with db.connect() as conn:
            status = "validated" if _validatable(spec) else "draft"
            repository.update_draft(conn, draft_id, spec=spec, status=status)
        st.success(f"Draft saved ({status}).")


def _validatable(spec: dict) -> bool:
    """Same gate as the create button (plan §11.2)."""
    has_name = bool(spec.get("name"))
    has_batch = (spec.get("batch_size_l") or 0) >= 0.5
    has_fermentables = bool(spec.get("fermentables"))
    blocking_missing = [m for m in (spec.get("missing_fields") or [])
                        if "out of range" in m or "not a number" in m]
    return has_name and has_batch and has_fermentables and not blocking_missing


def _create_section(settings: dict, spec: dict, draft) -> None:
    """Create-only write-back (plan §11.3): preview -> explicit checkbox ->
    ONE `POST /v2/recipes` -> audit. No update, no delete, no inventory
    calls; the model never reaches this code path."""
    if draft["status"] == "created":
        st.success(f"Created in Brewfather (id {draft['brewfather_id']}).")
        return
    st.divider()
    can_create = _validatable(spec)
    if not can_create:
        st.caption("Create needs: a name, batch size >= 0.5 L, at least one "
                   "fermentable, and no unresolved validation errors.")
    if not settings["enabled"]:
        st.button("➕ Create in Brewfather", disabled=True, use_container_width=True)
        st.caption("Connect Brewfather to create this recipe.")
        return
    if not settings.get("allow_writes", False):
        st.button("➕ Create in Brewfather", disabled=True, use_container_width=True)
        st.caption("Recipe creation is disabled (allow_writes: false).")
        return

    credentials = brewfather_credentials(settings)
    if credentials is None:
        st.button("➕ Create in Brewfather", disabled=True, use_container_width=True)
        st.caption("Brewfather credentials missing (user id / API key).")
        return

    payload = build_payload(spec)
    with st.expander("Create in Brewfather — preview", expanded=True):
        st.caption(
            "Target account (user id): " + credentials[0][:4] + "… "
            "· this creates ONE NEW recipe; the app never updates or deletes."
        )
        st.code(json.dumps(payload, indent=2, ensure_ascii=False), language="json")
        confirmed = st.checkbox("This creates a new recipe in my Brewfather account.")
        if st.button(
            "Confirm — create in Brewfather", type="primary",
            disabled=not confirmed or not can_create, use_container_width=True,
        ):
            ok, message = create_draft_in_brewfather(draft["id"], settings)
            (st.success if ok else st.error)(message)
            if ok:
                st.rerun()


def build_payload(spec: dict) -> dict:
    """Draft spec -> the exact Brewfather create payload.

    - metric throughout (the extractor already converted);
    - only stated fields are sent (no invented defaults);
    - NO equipment object: equipment is out of scope (plan §3.8); if
      Brewfather rejects that, the create stops with a clear message;
    - source attribution goes into `notes` (plan §10.1 item 10);
    - `mash`/`fermentation` stay LOCAL until the live API shape is
      confirmed (plan §10.1 item 7) — the plan renders them in the app.
    """
    def lines(kind: str, mapping: dict[str, str]) -> list[dict]:
        out = []
        for line in spec.get(kind) or []:
            if not line.get("name"):
                continue
            out.append({
                api_key: line[spec_key]
                for api_key, spec_key in mapping.items()
                if line.get(spec_key) is not None
            })
        return out

    payload: dict = {
        "name": spec.get("name") or "Untitled draft",
        "fermentables": lines("fermentables", {
            "name": "name", "amount": "amount", "type": "type",
            "color": "color", "supplier": "supplier"}),
        "hops": lines("hops", {
            "name": "name", "amount": "amount", "alpha": "alpha",
            "use": "use", "time": "time", "timeUnit": "time_unit"}),
        "yeasts": lines("yeasts", {
            "name": "name", "amount": "amount", "unit": "unit",
            "form": "form", "laboratory": "lab"}),
        "miscs": lines("miscs", {
            "name": "name", "amount": "amount", "unit": "unit",
            "use": "use", "time": "time", "timeUnit": "time_unit"}),
    }
    scalars = {
        "batchSize": "batch_size_l", "boilTime": "boil_time_min",
        "efficiency": "efficiency_pct", "og": "og", "fg": "fg",
        "ibu": "ibu", "color": "srm", "abv": "abv",
        "type": "type", "styleName": "style",
    }
    for api_key, spec_key in scalars.items():
        if spec.get(spec_key) is not None:
            payload[api_key] = spec[spec_key]
    if spec.get("source_attribution"):
        payload["notes"] = spec["source_attribution"]
    return payload


def create_draft_in_brewfather(draft_id: int, settings: dict,
                               cfg: dict | None = None,
                               provider_factory=None) -> tuple[bool, str]:
    """The confirmed create: exactly one POST, then audit + id.

    Double-submit guard: a conditional UPDATE claims the draft
    (`brewfather_id = 'pending'`) before the POST — a second click sees the
    claim and no-ops. A failed POST releases the claim and leaves the draft
    intact with the API error (plan §11.3).
    """
    import hashlib

    cfg = cfg or load_config()
    if not settings.get("allow_writes", False):
        return False, "writes are disabled (allow_writes: false)"
    credentials = brewfather_credentials(settings)
    if credentials is None:
        return False, "credentials missing"
    db_path = cfg.get("user_db")
    with db.connect(db_path) as conn:
        draft = repository.get_draft(conn, draft_id)
        if draft is None:
            return False, "draft not found"
        if draft["status"] == "created" and draft["brewfather_id"]:
            return False, (f"already created ({draft['brewfather_id']}) — "
                           "doing nothing")
        # claim: only one concurrent confirm may hold 'pending'
        cursor = conn.execute(
            "UPDATE recipe_drafts SET brewfather_id = 'pending' "
            "WHERE id = ? AND brewfather_id IS NULL",
            (draft_id,),
        )
        if cursor.rowcount != 1:
            return False, "creation already in progress — doing nothing"
        payload = build_payload(json.loads(draft["spec_json"]))
        payload_hash = hashlib.sha256(
            json.dumps(payload, sort_keys=True, ensure_ascii=False)
            .encode("utf-8")).hexdigest()

    factory = provider_factory or _default_provider
    provider = factory(credentials[0], credentials[1], settings, cfg)
    try:
        brewfather_id = provider.create_recipe(payload)
    except Exception as exc:  # noqa: BLE001 — recoverable: the draft stays
        error = f"{type(exc).__name__}: {exc}"
        with db.connect(db_path) as conn:
            repository.update_draft(conn, draft_id, brewfather_id=None,
                                    error=error)
            repository.record_write(
                conn, action="create_recipe", target="brewfather",
                draft_id=draft_id, payload_hash=payload_hash,
                result=f"failed: {error}")
        return False, f"create failed — the draft is intact and editable: {error}"
    with db.connect(db_path) as conn:
        repository.update_draft(conn, draft_id, status="created",
                                brewfather_id=brewfather_id, error=None)
        repository.record_write(
            conn, action="create_recipe", target="brewfather",
            draft_id=draft_id, payload_hash=payload_hash,
            result="created", brewfather_id=brewfather_id)
    return True, f"Created in Brewfather (id {brewfather_id})."


def _default_provider(user_id: str, api_key: str, settings: dict, cfg: dict):
    from integrations.brewfather.client import BrewfatherClient
    from integrations.brewfather.provider import BrewfatherProvider
    client = BrewfatherClient(
        user_id, api_key,
        base_url=settings["base_url"],
        allow_writes=settings["allow_writes"],
        timeout_s=settings["sync"]["request_timeout_s"],
    )
    return BrewfatherProvider(client, settings=settings)


def _draft_list() -> None:
    """Resume an interrupted session (plan §13)."""
    with db.connect() as conn:
        drafts = repository.list_drafts(conn)
    if not drafts:
        return
    with st.expander("Saved drafts", expanded=False):
        for draft in drafts:
            label = (f"#{draft['id']} · {draft['status']} · "
                     f"{(draft['created_at'] or '')[:16]}")
            col_a, col_b = st.columns([3, 1])
            col_a.caption(label)
            if col_b.button("Resume", key=f"resume_{draft['id']}"):
                st.session_state.import_draft_id = draft["id"]
                st.session_state.import_source = draft["source_text"] or ""
                st.rerun()


def _reset_draft() -> None:
    for key in ("import_draft_id", "import_source", "force_parse", "pending_import"):
        st.session_state.pop(key, None)


def chat_proposal(text: str, cfg: dict) -> str:
    """Chat paste hook (plan §13): extract ONCE (outside the tool loop),
    propose the draft + deterministic plan, offer review.

    Nothing is saved or created from chat: the spec waits in session state
    until the user opens the review, which is what creates the DB draft
    (plan §18 decision 9). The proposal replaces the free-form answer for
    this turn; follow-up questions use the normal chat path with the draft
    as personal context.
    """
    from personal.plan import render_plan
    with st.spinner("Extracting the recipe (one local LLM call)..."):
        try:
            spec = extract_recipe(text, cfg=cfg)
        except ExtractError as exc:
            return (
                "I can see a recipe in your message, but extraction failed: "
                f"{exc}. Nothing was saved. Paste the text into the Import "
                "recipe tab and review it there."
            )
        except Exception as exc:  # noqa: BLE001
            return (
                f"Extraction failed unexpectedly ({type(exc).__name__}: "
                f"{exc}). Nothing was saved."
            )
    st.session_state["pending_import"] = {"source": text, "spec": spec}
    missing = "; ".join(spec.get("missing_fields") or []) or "none"
    proposals = ""
    for suggestion in spec.get("suggestions") or []:
        proposals += (f"- **Suggested {suggestion['field']}**: "
                      f"{suggestion['value']} ({suggestion['reason']})\n")
    proposal_text = (
        "I read your recipe. Proposed draft (nothing is created yet):\n\n"
        f"- **Name:** {spec.get('name') or 'not stated'}\n"
        f"- **Style:** {spec.get('style') or 'not stated'}\n"
        f"- **Batch size:** "
        f"{spec.get('batch_size_l') or 'not stated'} L\n"
        f"- **Missing/not stated:** {missing}\n"
        + (proposals or "")
        + f"\n**Proposed process plan**\n\n```text\n{render_plan(spec)}\n```"
    )
    if st.button("📋 Review draft"):
        st.session_state.view_pills = "Import recipe"
        st.rerun()
    return proposal_text
