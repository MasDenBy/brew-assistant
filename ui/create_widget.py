"""Shared exact-preview → explicit-confirm → one-create implementation.

The model never imports or calls this module. Both chat and the Import tab
render the same widget; only UI code invokes the create service. The confirmed
payload must equal the payload rebuilt from the current stored draft, closing
the old preview-A/post-B race. No update/delete/inventory-write path exists.
"""
from __future__ import annotations

import hashlib
import json

import streamlit as st

from config import brewfather_credentials, load_config
from personal import db, draft_ops, repository


def build_payload(spec: dict) -> dict:
    """Draft spec -> exact Brewfather create payload (stated fields only)."""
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
    # Equipment/mash/fermentation deliberately stay local in MVP.
    return payload


def payload_hash(payload: dict) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def create_draft_in_brewfather(
    draft_id: int,
    settings: dict,
    cfg: dict | None = None,
    provider_factory=None,
    expected_payload: dict | None = None,
) -> tuple[bool, str]:
    """Confirmed create-only write, with exact-preview and claim guards.

    `expected_payload` is the dict the user reviewed. If the stored draft no
    longer builds that exact payload, no claim or network call occurs.
    """
    cfg = cfg or load_config()
    if not settings.get("enabled", False):
        return False, "Brewfather is not connected"
    if not settings.get("allow_writes", False):
        return False, "writes are disabled (allow_writes: false)"
    credentials = brewfather_credentials(settings)
    if credentials is None:
        return False, "credentials missing"
    db_path = cfg.get("user_db")

    with db.connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        draft = repository.get_draft(conn, draft_id)
        if draft is None:
            return False, "draft not found"
        if draft["status"] == "created":
            return False, (f"already created ({draft['brewfather_id']}) — "
                           "doing nothing")
        if draft["brewfather_id"] == "pending":
            return False, "creation already in progress — doing nothing"
        current_spec = json.loads(draft["spec_json"])
        blockers = draft_ops.validation_blockers(current_spec)
        if blockers:
            return False, "draft is not ready to create: " + "; ".join(blockers)
        payload = build_payload(current_spec)
        if expected_payload is not None and payload != expected_payload:
            return False, (
                "draft changed since the preview — no recipe was created; "
                "review the updated payload and confirm again"
            )
        digest = payload_hash(payload)
        cursor = conn.execute(
            "UPDATE recipe_drafts SET brewfather_id = 'pending' "
            "WHERE id = ? AND brewfather_id IS NULL AND spec_json = ?",
            (draft_id, draft["spec_json"]),
        )
        if cursor.rowcount != 1:
            return False, "draft changed or creation is in progress — doing nothing"

    try:
        factory = provider_factory or _default_provider
        provider = factory(credentials[0], credentials[1], settings, cfg)
        brewfather_id = provider.create_recipe(payload)
    except Exception as exc:  # noqa: BLE001 — recoverable: draft stays editable
        error = f"{type(exc).__name__}: {exc}"
        with db.connect(db_path) as conn:
            repository.update_draft(conn, draft_id, brewfather_id=None, error=error)
            repository.record_write(
                conn, action="create_recipe", target="brewfather",
                draft_id=draft_id, payload_hash=digest, result=f"failed: {error}",
            )
        return False, f"create failed — the draft is intact and editable: {error}"

    with db.connect(db_path) as conn:
        repository.update_draft(
            conn, draft_id, status="created", brewfather_id=brewfather_id, error=None,
        )
        repository.record_write(
            conn, action="create_recipe", target="brewfather",
            draft_id=draft_id, payload_hash=digest,
            result="created", brewfather_id=brewfather_id,
        )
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


def render(
    settings: dict,
    spec: dict,
    draft,
    *,
    cfg: dict | None = None,
    surface: str,
) -> None:
    """Render one rerun-safe shared widget on chat or the Import tab."""
    if draft["status"] == "created":
        st.success(f"Created in Brewfather (id {draft['brewfather_id']}).")
        return
    blockers = draft_ops.validation_blockers(spec)
    if blockers:
        st.button("➕ Create in Brewfather", disabled=True,
                  use_container_width=True, key=f"create_invalid_{surface}_{draft['id']}")
        st.caption("Create needs: " + "; ".join(blockers))
        return
    if not settings["enabled"]:
        st.button("➕ Create in Brewfather", disabled=True,
                  use_container_width=True, key=f"create_disconnected_{surface}_{draft['id']}")
        st.caption("Connect Brewfather to create this recipe.")
        return
    if not settings.get("allow_writes", False):
        st.button("➕ Create in Brewfather", disabled=True,
                  use_container_width=True, key=f"create_writes_{surface}_{draft['id']}")
        st.caption("Recipe creation is disabled (allow_writes: false).")
        return
    credentials = brewfather_credentials(settings)
    if credentials is None:
        st.button("➕ Create in Brewfather", disabled=True,
                  use_container_width=True, key=f"create_creds_{surface}_{draft['id']}")
        st.caption("Brewfather credentials missing (user id / API key).")
        return

    cfg = cfg or load_config()
    payload = build_payload(spec)
    digest = payload_hash(payload)
    key_prefix = f"create_{surface}_{draft['id']}_{digest[:12]}"
    with st.expander("Create in Brewfather — exact payload preview", expanded=True):
        st.caption(
            "Target account (user id): " + credentials[0][:4] + "… "
            "· this creates ONE NEW recipe; the app never updates or deletes."
        )
        st.code(json.dumps(payload, indent=2, ensure_ascii=False), language="json")
        confirmed = st.checkbox(
            "This creates a new recipe in my Brewfather account.",
            key=f"{key_prefix}_confirm",
        )
        if st.button(
            "Confirm — create in Brewfather", type="primary",
            disabled=not confirmed, use_container_width=True,
            key=f"{key_prefix}_button",
        ):
            ok, message = create_draft_in_brewfather(
                draft["id"], settings, cfg=cfg, expected_payload=payload,
            )
            (st.success if ok else st.error)(message)
            if ok:
                st.rerun()
