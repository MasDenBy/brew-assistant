"""Brewfather UI surfaces: sidebar section, "Your data" panel, freshness.

- Sidebar: connection state, last-sync line, "Sync now" (subprocess — the
  same pattern as re-ingest: the network is touched outside the chat path
  and no handle is held in-process), "Clear personal data" (typed
  confirmation; ToS deletion duty).
- Chat: the "Your data" panel lists the exact records used (name, amount,
  record id); the freshness caption shows sync age and a stale warning.

All captions/state derive from the local SQLite store — nothing here calls
Brewfather directly; the subprocess does.
"""
from __future__ import annotations

import json
import subprocess
import sys

import streamlit as st

from config import brewfather_credentials, brewfather_settings
from personal import db, repository


def _last_sync_line() -> str | None:
    """'last sync: 12 min ago · 143 recipes · 61 items · 8 requests'."""
    try:
        with db.connect() as conn:
            states = repository.list_sync_state(conn)
    except FileNotFoundError:
        return None
    successes = [s["last_success_at"] for s in states if s["last_success_at"]]
    if not successes:
        return "not synced yet"
    from datetime import datetime, timezone

    from personal.render import humanize_age

    last = max(datetime.fromisoformat(s) for s in successes)
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    age_min = (datetime.now(timezone.utc) - last).total_seconds() / 60
    try:
        with db.connect() as conn:
            recipes = conn.execute(
                "SELECT COUNT(*) FROM recipes WHERE deleted_at IS NULL"
            ).fetchone()[0]
            items = conn.execute(
                "SELECT COUNT(*) FROM inventory_items WHERE deleted_at IS NULL"
            ).fetchone()[0]
    except FileNotFoundError:
        return None
    return (
        f"last sync: {humanize_age(age_min)} · {recipes} recipes · "
        f"{items} items"
    )


def render_sidebar(cfg: dict) -> None:
    """Sidebar "Brewfather" section (plan §13)."""
    settings = brewfather_settings(cfg)
    st.divider()
    st.subheader("Brewfather")

    if not settings["enabled"]:
        st.caption(
            "Brewfather: disabled — set integrations.brewfather.enabled in "
            "config.yaml to connect (public chat works without it)."
        )
        return
    if brewfather_credentials(settings) is None:
        st.caption(
            "Brewfather: enabled but credentials missing — set "
            f"{settings['user_id_env']} and {settings['api_key_env']} in .env."
        )
        return

    line = _last_sync_line()
    if line:
        st.caption(f"connection: ok · {line}")

    if st.button("🔄 Sync now", use_container_width=True):
        with st.spinner("Syncing Brewfather data..."):
            result = subprocess.run(
                [sys.executable, "-m", "integrations.brewfather.sync_cli",
                 "--force"],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace",
            )
        _show_sync_result(result)

    # ---- Clear personal data (typed confirmation; plan §18 decision 9) ----
    if "confirm_clear_personal" not in st.session_state:
        st.session_state.confirm_clear_personal = False
    if st.button("🗑️ Clear personal data", use_container_width=True):
        st.session_state.confirm_clear_personal = True
        st.rerun()
    if st.session_state.confirm_clear_personal:
        typed = st.text_input(
            "This drops the synced Brewfather tables, learned aliases, and "
            "local drafts (source text included). Type DELETE to confirm.",
            key="clear_personal_typed",
        )
        col_keep, col_clear = st.columns(2)
        if col_keep.button("Cancel", use_container_width=True):
            st.session_state.confirm_clear_personal = False
            st.rerun()
        if col_clear.button(
            "Delete data", type="primary", use_container_width=True,
            disabled=typed.strip().upper() != "DELETE",
        ):
            db.clear_personal_data()  # audit kept by default
            st.session_state.confirm_clear_personal = False
            st.success("Personal data cleared (the write audit was kept).")
            st.rerun()


def _show_sync_result(result: subprocess.CompletedProcess) -> None:
    """Parse the CLI's one JSON line; anything else is an error."""
    if result.returncode not in (0,):
        detail = (result.stderr.strip() or result.stdout.strip() or "")[-400:]
        st.error(f"Sync failed: {detail}")
        return
    lines = [ln for ln in result.stdout.splitlines() if ln.strip()]
    try:
        report = json.loads(lines[-1]) if lines else {}
    except json.JSONDecodeError:
        st.error("Sync failed: unreadable CLI output")
        return
    status = report.get("status")
    if status in ("ok", "partial"):
        resources = report.get("resources") or {}
        items = sum(r.get("items", 0) for r in resources.values())
        requests = report.get("requests", 0)
        verb = "Synced" if status == "ok" else "Partial sync"
        message = f"{verb}: {items} records · {requests} requests"
        if report.get("detail"):
            message += f" · {report['detail']}"
        (st.success if status == "ok" else st.warning)(message)
    else:
        st.error(f"Sync failed: {report.get('detail') or status}")


def render_personal_panel(records: list[dict]) -> None:
    """The "Your data" panel: exact personal records used for one answer."""
    with st.expander("Your data — personal records used for this answer"):
        for record in records:
            detail = f" — {record['detail']}" if record.get("detail") else ""
            st.markdown(f"- **{record['name']}**{detail} · `{record['id']}`")
