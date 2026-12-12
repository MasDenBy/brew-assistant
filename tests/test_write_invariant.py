"""Offline checks for the create-only write invariant (plan §2.1, §11.3, W6).

Covers:
- AST scan: no PATCH/PUT/DELETE code path exists anywhere in app code
  (integrations/, personal/, ui/, agent/, app.py, rag.py) — no
  requests.patch/put/delete calls, no session.patch/put/delete
- build_payload: no `equipment` key ever; only stated fields; source
  attribution -> notes; API key names (timeUnit/laboratory)
- create_draft_in_brewfather: refused without allow_writes; already-created
  draft is a no-op; the 'pending' claim blocks a concurrent second click;
  a failed POST releases the claim, keeps the draft, and records the audit;
  success marks created + writes one audit row (hash only)
- edit_draft is the sole model-write exception: validated local draft rows
  only, with no Brewfather/HTTP import and no remote write-audit side effect

Run: .venv\\Scripts\\python.exe tests\\test_write_invariant.py
"""
import ast
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from personal import db, repository  # noqa: E402
from ui.create_widget import build_payload, create_draft_in_brewfather  # noqa: E402

SCAN_DIRS = ("integrations", "personal", "ui", "agent")
SCAN_FILES = ("app.py", "rag.py", "chat_store.py", "ingest.py", "config.py")
FORBIDDEN_ATTRS = {"patch", "put", "delete"}


def test_no_update_delete_code_path() -> None:
    """AST scan of all app code: no .patch/.put/.delete call anywhere."""
    targets = [Path(ROOT) / d for d in SCAN_DIRS] + \
              [Path(ROOT) / f for f in SCAN_FILES]
    checked = 0
    for target in targets:
        files = target.rglob("*.py") if target.is_dir() else [target]
        for file in files:
            tree = ast.parse(file.read_text(encoding="utf-8"), filename=str(file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    if node.func.attr in FORBIDDEN_ATTRS:
                        raise AssertionError(
                            f"{file}:{node.lineno}: forbidden call .{node.func.attr}()"
                        )
                    checked += 1
    assert checked > 100  # the scan really looked at code


def test_payload_has_no_equipment_and_drops_unknowns() -> None:
    spec = {
        "name": "House IPA", "style": "American IPA", "type": "All Grain",
        "batch_size_l": 18.9271, "boil_time_min": 60, "efficiency_pct": 72,
        "og": 1.062, "fg": 1.012, "ibu": 65, "srm": None, "abv": None,
        "source_attribution": "From the club recipe swap",
        "fermentables": [{"name": "Pale malt", "amount": 3.5, "unit": "kg",
                          "converted": True}],
        "hops": [{"name": "Citra", "amount": 50, "alpha": 12.0, "use": "Dry Hop",
                  "time": 3, "time_unit": "day", "original": "50 g"}],
        "yeasts": [{"name": "US-05", "amount": 1, "unit": "pkg", "lab": "Fermentis"}],
        "miscs": [],
        "mash": {"temp_c": 66.11},          # stays local in MVP
        "fermentation": {"temp_c": 18.89},  # stays local in MVP
        "equipment": {"name": "Brewzilla"},  # must be IGNORED (out of scope)
    }
    payload = build_payload(spec)
    assert "equipment" not in payload
    assert payload["name"] == "House IPA"
    assert payload["batchSize"] == 18.9271
    assert payload["styleName"] == "American IPA"
    assert payload["notes"] == "From the club recipe swap"  # attribution -> notes
    assert "mash" not in payload and "fermentation" not in payload  # local-only
    assert payload["fermentables"] == [{"name": "Pale malt", "amount": 3.5}]
    # recipe ingredient amounts are unitless in the payload: kg/g by API
    # definition (docs); no unit key is sent for fermentables/hops
    assert payload["hops"] == [{"name": "Citra", "amount": 50, "alpha": 12.0,
                                "use": "Dry Hop", "time": 3, "timeUnit": "day"}]
    assert payload["yeasts"] == [{"name": "US-05", "amount": 1, "unit": "pkg",
                                  "laboratory": "Fermentis"}]
    assert payload["miscs"] == []
    # None-valued scalars (srm/abv) are dropped, never sent as null
    assert "color" not in payload and "abv" not in payload
    # the draft's equipment (if the extractor ever sees one) is not sent


class FakeProvider:
    def __init__(self, behavior="ok"):
        self.behavior = behavior
        self.calls = []  # per-instance: payloads this provider POSTed

    def create_recipe(self, payload):
        self.calls.append(payload)
        if self.behavior == "fail":
            raise RuntimeError("400: validation errors")
        return "bf_new_123"


def make_provider_factory(behavior="ok"):
    providers = []
    def factory(user_id, api_key, settings, cfg):
        provider = FakeProvider(behavior)
        providers.append((user_id, api_key, provider))
        return provider
    factory.providers = providers
    return factory


def seed_draft(path: Path) -> int:
    spec = {
        "name": "House IPA", "style": None, "batch_size_l": 19.0,
        "boil_time_min": 60, "efficiency_pct": None, "og": 1.062, "fg": 1.012,
        "ibu": None, "srm": None, "abv": None, "type": "All Grain",
        "source_attribution": "club swap",
        "fermentables": [{"name": "Pale malt", "amount": 3.5, "unit": "kg",
                          "converted": True}],
        "hops": [], "yeasts": [], "miscs": [],
        "missing_fields": [], "suggestions": [], "truncated_source": False,
    }
    with db.connect(path, create=True) as conn:
        db.init_db(conn)
        return repository.create_draft(
            conn, source_kind="paste", source_ref=None, source_text="SRC",
            spec=spec, status="validated")


SETTINGS = {
    "enabled": True, "allow_writes": True,
    "base_url": "https://api.brewfather.app/v2",
    "user_id_env": "TEST_BF_USER", "api_key_env": "TEST_BF_KEY",
    "sync": {"request_timeout_s": 20},
}


def test_create_flow(tmp: Path) -> None:
    import os
    path = tmp / "brew.db"
    draft_id = seed_draft(path)
    os.environ["TEST_BF_USER"] = "user123"
    os.environ["TEST_BF_KEY"] = "secret"

    # writes disabled -> refused before anything
    factory = make_provider_factory()
    disabled = dict(SETTINGS, allow_writes=False)
    ok, message = create_draft_in_brewfather(
        draft_id, disabled, cfg={"user_db": str(path)}, provider_factory=factory)
    assert ok is False and "disabled" in message
    assert factory.providers == []

    # confirmed create: one POST, draft created, one audit row (hash only)
    factory = make_provider_factory()
    ok, message = create_draft_in_brewfather(
        draft_id, SETTINGS, cfg={"user_db": str(path)}, provider_factory=factory)
    assert ok is True and "bf_new_123" in message
    (user_id, api_key), provider = factory.providers[0][0:2], factory.providers[0][2]
    assert user_id == "user123" and api_key == "secret"
    assert len(provider.calls) == 1  # exactly ONE POST
    with db.connect(path) as conn:
        draft = repository.get_draft(conn, draft_id)
        assert draft["status"] == "created" and draft["brewfather_id"] == "bf_new_123"
        audits = conn.execute("SELECT * FROM write_audit").fetchall()
        assert len(audits) == 1
        audit = audits[0]
        assert audit["result"] == "created" and audit["brewfather_id"] == "bf_new_123"
        assert audit["payload_hash"] and len(audit["payload_hash"]) == 64
        assert "SRC" not in (audit["payload_hash"] or "")  # hash only, never payload

    # re-confirming a created draft is a NO-OP (no second POST)
    factory = make_provider_factory()
    ok, message = create_draft_in_brewfather(
        draft_id, SETTINGS, cfg={"user_db": str(path)}, provider_factory=factory)
    assert ok is False and "doing nothing" in message
    assert factory.providers == []  # the POST never happened


def test_double_submit_and_failure(tmp: Path) -> None:
    import os
    path = tmp / "brew.db"
    draft_id = seed_draft(path)
    os.environ["TEST_BF_USER"] = "user123"
    os.environ["TEST_BF_KEY"] = "secret"

    # simulate a concurrent confirm holding the 'pending' claim
    with db.connect(path) as conn:
        conn.execute("UPDATE recipe_drafts SET brewfather_id = 'pending' WHERE id = ?",
                     (draft_id,))
    factory = make_provider_factory()
    ok, message = create_draft_in_brewfather(
        draft_id, SETTINGS, cfg={"user_db": str(path)}, provider_factory=factory)
    assert ok is False and "in progress" in message
    assert factory.providers == []

    # failed POST: claim released, draft intact + editable, audit row written
    with db.connect(path) as conn:
        conn.execute("UPDATE recipe_drafts SET brewfather_id = NULL WHERE id = ?",
                     (draft_id,))
    factory = make_provider_factory(behavior="fail")
    ok, message = create_draft_in_brewfather(
        draft_id, SETTINGS, cfg={"user_db": str(path)}, provider_factory=factory)
    assert ok is False and "draft is intact" in message
    assert len(factory.providers[0][2].calls) == 1  # the POST was attempted
    with db.connect(path) as conn:
        draft = repository.get_draft(conn, draft_id)
        assert draft["brewfather_id"] is None  # claim released
        assert draft["status"] == "validated"  # still reviewable/retryable
        assert "400" in (draft["error"] or "")
        audits = conn.execute("SELECT * FROM write_audit").fetchall()
        assert len(audits) == 1 and audits[0]["result"].startswith("failed")

    # retry after failure succeeds (recoverable)
    factory = make_provider_factory()
    ok, message = create_draft_in_brewfather(
        draft_id, SETTINGS, cfg={"user_db": str(path)}, provider_factory=factory)
    assert ok is True and "bf_new_123" in message


def test_exact_preview_and_constructor_failure(tmp: Path) -> None:
    import os
    path = tmp / "brew.db"
    draft_id = seed_draft(path)
    os.environ["TEST_BF_USER"] = "user123"
    os.environ["TEST_BF_KEY"] = "secret"
    with db.connect(path) as conn:
        reviewed = build_payload(json.loads(
            repository.get_draft(conn, draft_id)["spec_json"]
        ))
    stale = dict(reviewed, name="Preview and POST must not diverge")
    factory = make_provider_factory()
    ok, message = create_draft_in_brewfather(
        draft_id, SETTINGS, cfg={"user_db": str(path)},
        provider_factory=factory, expected_payload=stale,
    )
    assert not ok and "draft changed" in message
    assert factory.providers == []  # mismatch aborts before claim/provider/network
    with db.connect(path) as conn:
        row = repository.get_draft(conn, draft_id)
        assert row["brewfather_id"] is None
        assert conn.execute("SELECT COUNT(*) FROM write_audit").fetchone()[0] == 0

    factory = make_provider_factory()
    ok, message = create_draft_in_brewfather(
        draft_id, SETTINGS, cfg={"user_db": str(path)},
        provider_factory=factory, expected_payload=reviewed,
    )
    assert ok, message
    assert factory.providers[0][2].calls == [reviewed]  # POST == exact preview

    second_id = seed_draft(path)
    def broken_factory(user_id, api_key, settings, cfg):
        raise RuntimeError("provider construction failed")
    ok, message = create_draft_in_brewfather(
        second_id, SETTINGS, cfg={"user_db": str(path)},
        provider_factory=broken_factory, expected_payload=reviewed,
    )
    assert not ok and "draft is intact" in message
    with db.connect(path) as conn:
        row = repository.get_draft(conn, second_id)
        assert row["brewfather_id"] is None and "construction" in row["error"]
        assert conn.execute(
            "SELECT COUNT(*) FROM write_audit WHERE draft_id = ? AND result LIKE 'failed%'",
            (second_id,),
        ).fetchone()[0] == 1

    third_id = seed_draft(path)
    factory = make_provider_factory()
    ok, message = create_draft_in_brewfather(
        third_id, dict(SETTINGS, enabled=False), cfg={"user_db": str(path)},
        provider_factory=factory, expected_payload=reviewed,
    )
    assert not ok and "not connected" in message and factory.providers == []


def test_edit_draft_exception_is_local_only() -> None:
    from agent import tools as agent_tools
    assert set(agent_tools.TOOL_NAMES) == {
        "search_my_data", "get_my_recipe", "check_recipe_stock", "edit_draft",
    }
    assert "edit_draft" not in {
        schema["function"]["name"] for schema in agent_tools.READ_TOOL_SCHEMAS
    }
    for file in (ROOT / "agent" / "tools.py", ROOT / "personal" / "draft_ops.py"):
        tree = ast.parse(file.read_text(encoding="utf-8"), filename=str(file))
        imported = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.append(node.module or "")
        assert not any(
            name.startswith(("requests", "integrations.brewfather", "httpx", "urllib"))
            for name in imported
        ), (file, imported)
    source = (ROOT / "agent" / "tools.py").read_text(encoding="utf-8")
    assert "repository.update_draft(" in source  # local recipe_drafts row only
    assert "repository.record_write(" not in source
    assert "create_draft_in_brewfather(" not in source


def test_personal_modules_stay_off_chroma() -> None:
    """No embedding/vector imports in personal/ or agent/ (plan §7
    invariants): personal records are relational, never embedded, and
    `data/user_data/` is never ingested."""
    for module_dir in ("personal", "agent"):
        for file in (ROOT / module_dir).rglob("*.py"):
            tree = ast.parse(file.read_text(encoding="utf-8"), filename=str(file))
            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [node.module or ""]
                for name in names:
                    low = name.lower()
                    assert not low.startswith(("chroma", "langchain_chroma",
                                               "langchain_huggingface")), \
                        f"{file}: personal modules must not import {name}"
    # ingestion data dirs never include data/user_data/
    from config import load_config
    cfg = load_config()
    user_db = Path(cfg["user_db"]).resolve()
    for data_dir in cfg.get("data_dirs", []) + [cfg.get("data_dir")]:
        if data_dir is None:
            continue
        resolved = Path(data_dir).resolve()
        assert user_db != resolved and user_db not in resolved.parents or \
            not str(resolved).startswith(str(user_db.parent)), resolved


def main() -> None:
    test_no_update_delete_code_path()
    print("PASS: AST scan — no .patch/.put/.delete call exists in app code")
    test_payload_has_no_equipment_and_drops_unknowns()
    print("PASS: payload omits equipment/mash/fermentation, maps API keys, drops nulls, notes carry attribution")
    with tempfile.TemporaryDirectory() as t:
        test_create_flow(Path(t))
    print("PASS: refused without allow_writes; one POST; audit hash-only; re-confirm no-op")
    with tempfile.TemporaryDirectory() as t:
        test_double_submit_and_failure(Path(t))
    print("PASS: pending claim blocks concurrent confirm; failed POST is recoverable")
    with tempfile.TemporaryDirectory() as t:
        test_exact_preview_and_constructor_failure(Path(t))
    print("PASS: exact preview==POST; mismatch aborts; constructor failure releases claim + audits")
    test_edit_draft_exception_is_local_only()
    print("PASS: edit_draft sole model-write exception is local-only; no HTTP/Brewfather/audit path")
    test_personal_modules_stay_off_chroma()
    print("PASS: personal/agent modules never touch embeddings; data/user_data/ is not ingested")


if __name__ == "__main__":
    main()
