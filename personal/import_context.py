"""Live context for conversational recipe-import mode.

Every build rereads the active local draft and recomputes deterministic stock
coverage. Draft and process-plan text is never truncated; only the optional
compact inventory tail is capped. All output is untrusted `<user_data>` and
personal records remain outside Chroma.
"""
from __future__ import annotations

import json

from config import brewfather_settings
from personal import draft_ops, plan, prefetch, render, repository, stock


def import_mode_active(cfg: dict, conn) -> tuple[bool, str | None]:
    """Central §8 gate; never performs a network connection probe.

    Draft import is available when the optional integration is enabled. A
    missing inventory sync removes coverage/inventory suggestions, not local
    drafts or the independently gated create flow.
    """
    settings = brewfather_settings(cfg)
    if not settings["enabled"]:
        return False, "Brewfather is disabled — recipe discussion only; no chat import draft"
    if conn is None:
        return True, "no inventory synced — coverage not available"
    count = conn.execute(
        "SELECT COUNT(*) FROM inventory_items WHERE deleted_at IS NULL"
    ).fetchone()[0]
    if not count:
        return True, "no inventory synced — coverage not available"
    return True, None


def draft_reply_prefix(spec: dict) -> str:
    """Deterministic visible draft that opens the import-start reply.

    The brewer must see exactly what was extracted and saved before any model
    commentary, so the recipe is rendered in code (never by the LLM) and shown
    above the model's review notes.
    """
    spec = spec or {}
    return (
        "Saved as a local draft — please check the details:\n\n```text\n"
        + draft_ops.render_draft_summary(spec)
        + "\n```\n\nExtracted process plan:\n\n```text\n"
        + plan.render_plan(spec)
        + "\n```"
    )


def style_pin_candidates(spec: dict) -> list[str]:
    """Style phrases to try, in priority order, for the import style pin.

    The detected style field first (possibly the extractor's guess — the
    brewer can correct it with edit_draft and the pin follows the
    correction on the next turn). Without a style field, trailing word
    windows of the recipe name stand in: names carry brand words no
    guideline title contains ("Just Lite American Lager" -> the full name
    fails, "Lite American Lager" matches), capped at the last 4 words.
    Empty when neither says anything style-like.
    """
    spec = spec or {}
    out: list[str] = []
    if spec.get("style"):
        out.append(str(spec["style"]))
    name = str(spec.get("name") or "").strip()
    if name:
        words = name.split()
        for n in range(min(len(words), 4), 1, -1):
            window = " ".join(words[-n:])
            if window not in out:
                out.append(window)
    return out


def _aliases(conn) -> dict[str, dict[str, str]]:
    aliases: dict[str, dict[str, str]] = {
        kind: {} for kind in draft_ops.KINDS
    }
    for row in repository.list_aliases(conn):
        aliases.setdefault(row["kind"], {})[row["alias_norm"]] = row["canonical_norm"]
    return aliases


def build(cfg: dict, conn, draft_id: int) -> prefetch.PersonalContext:
    """Render active draft + plan + fresh coverage + optional inventory."""
    settings = brewfather_settings(cfg)
    row = repository.get_draft(conn, draft_id)
    if row is None:
        raise ValueError(f"draft {draft_id} not found")
    spec = json.loads(row["spec_json"])
    items = repository.list_inventory(conn) if settings["enabled"] else []
    _, inventory_notice = import_mode_active(cfg, conn)

    draft_record = {
        "kind": "recipe_draft", "name": spec.get("name") or "Untitled draft",
        "id": draft_id, "detail": "local import draft — not created in Brewfather",
    }
    blocks = [
        "local recipe draft (not created in Brewfather):\n"
        + draft_ops.render_draft_summary(spec),
        "deterministic process plan:\n" + plan.render_plan(spec),
    ]
    inventory_records: list[dict] = []
    inventory_text = ""
    if settings["enabled"] and items:
        coverage = stock.check_spec_stock(conn, spec, aliases_by_kind=_aliases(conn))
        blocks.append(
            "stock coverage (computed now; quote verbatim, do not recompute):\n"
            + stock.render_coverage(coverage)
        )
        inventory_text, inventory_records = prefetch._render_inventory(items)
    else:
        notice = inventory_notice or "coverage not available"
        if not settings["enabled"]:
            notice = "no inventory connected — coverage not available"
        blocks.append("stock coverage:\n" + notice)

    fixed = "\n\n".join(blocks)
    records = [draft_record, *inventory_records]
    caption = prefetch._freshness(
        conn, settings["sync"]["warn_after_minutes"]
    ) if settings["enabled"] else None

    max_chars = int((cfg.get("agent") or {}).get("import_context_max_chars", 6000))
    # Match prefetch's envelope allowance. If the fixed draft itself exceeds
    # the budget, preserve it intact and explicitly omit the inventory tail;
    # cutting a draft or its closing envelope would be worse than overflow.
    inventory_budget = max_chars - 40 - len(fixed)
    raw = fixed
    if inventory_text:
        if inventory_budget <= 0:
            raw += "\n\ninventory omitted — draft and coverage exceed the import context budget"
        else:
            tail = "\n\n" + inventory_text
            raw += render.truncate(tail, inventory_budget)

    return prefetch.PersonalContext(
        intent="import",
        text=render.wrap_user_data(raw),
        records=records,
        caption=caption,
    )
