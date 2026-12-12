"""Offline checks for the bounded tool loop (plan W4).

Covers:
- schema safety: three remote-read tools plus the active-local-draft edit
  exception; flat string args; no remote create/sync/delete/adjust/write tool
- tool execution against a seeded store: wrapped output, compact text,
  unknown tool/scope/bad args are structured error TEXT (never raised)
- edit_draft: validated persisted add/update/remove/header edits, ops log,
  created/pending/missing-draft guards, no inventory/audit/remote writes
- missing DB: error text telling the user to sync, not a crash
- loop: tool steps bounded by max_tool_steps; final message list carries the
  tool outputs and deterministic edit echoes; edit schema only with an active
  draft; prefetch-only when unsupported/disabled; invalid-call degradation
Run: .venv\\Scripts\\python.exe tests\\test_agent_tools.py
"""
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent import loop, tools  # noqa: E402
from langchain_core.messages import AIMessage, ToolMessage  # noqa: E402
from personal import db, repository  # noqa: E402

ENABLED_CFG = {
    "integrations": {"brewfather": {"enabled": True}},
    "agent": {"tools": "auto", "max_tool_steps": 3},
}
DISABLED_CFG = {"integrations": {"brewfather": {"enabled": False}}}

RECIPE = {
    "id": "r1", "name": "House IPA", "style_name": "American IPA",
    "type": "All Grain", "batch_size": 19.0, "boil_time": 60.0,
    "efficiency": 72.0, "og": 1.062, "fg": 1.012, "abv": 6.5, "ibu": 65.0,
    "color": 8.6, "updated_at": "2026-11-20T18:12:44Z", "raw_json": "{}",
    "hops": [{"name": "Citra", "amount_g": 50.0, "use": "Dry Hop",
              "time": 3, "time_unit": "day", "alpha": 12.0}],
}
HOPS = [
    {"id": "h1", "name": "Citra (US)", "amount": 425.0, "unit": "g",
     "alpha": 12.0, "supplier": None, "type": "Pellet",
     "updated_at": None, "raw_json": "{}"},
]


class FakeLLM:
    """Returns queued AIMessages; records bind_tools calls."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.bound: list = []
        self.calls: list = []  # messages seen by each invoke

    def bind_tools(self, schemas):
        self.bound.append(list(schemas))
        return self

    def invoke(self, messages):
        self.calls.append(list(messages))
        return self.responses.pop(0)


def seed(path: Path) -> None:
    with db.connect(path, create=True) as conn:
        db.init_db(conn)
        repository.upsert_recipe(conn, dict(RECIPE))
        repository.upsert_inventory_items(conn, "hops", HOPS)


def draft_spec() -> dict:
    return {
        "name": "Chat IPA", "style": "American IPA", "type": "All Grain",
        "batch_size_l": 19.0, "boil_time_min": 60.0, "efficiency_pct": 72.0,
        "fermentables": [{"name": "Pale Ale", "amount": 5.0, "unit": "kg"}],
        "hops": [{"name": "Cascade", "amount": 50.0, "unit": "g", "alpha": 6.0}],
        "yeasts": [{"name": "US-05", "amount": 1.0, "unit": "pkg"}],
        "miscs": [], "missing_fields": [],
    }


def seed_draft(path: Path, status: str = "draft") -> int:
    with db.connect(path) as conn:
        return repository.create_draft(
            conn, source_kind="paste", source_ref=None, source_text="source",
            spec=draft_spec(), status=status,
        )


def tool_call(name: str, args: dict, id: str = "call_1") -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": id}])


# ---------------------------------------------------------------- schemas ---

def test_schema_safety() -> None:
    assert len(tools.READ_TOOL_SCHEMAS) == 3
    assert len(tools.TOOL_SCHEMAS) == 4  # three reads + local-draft exception
    names = {s["function"]["name"] for s in tools.TOOL_SCHEMAS}
    assert names == {
        "search_my_data", "get_my_recipe", "check_recipe_stock", "edit_draft",
    }
    assert "edit_draft" not in {
        s["function"]["name"] for s in tools.READ_TOOL_SCHEMAS
    }
    forbidden = ("create", "sync", "delete", "adjust", "update", "write", "patch")
    for schema in tools.TOOL_SCHEMAS:
        fn = schema["function"]
        assert not any(w in fn["name"].lower() for w in forbidden), fn["name"]
        params = fn["parameters"]
        assert params.get("type") == "object"
        for prop_name, prop in params.get("properties", {}).items():
            assert prop.get("type") == "string", (fn["name"], prop_name)
            if "enum" in prop:
                assert all(isinstance(v, str) for v in prop["enum"])
            assert "properties" not in prop  # flat args, no nested objects
        assert set(params.get("required", [])) <= set(params.get("properties", {}))
        assert "draft_id" not in params.get("properties", {})  # server-owned identity
    for schema in tools.TOOL_SCHEMAS:
        name = schema["function"]["name"]
        required = schema["function"]["parameters"]["required"]
        if name in ("get_my_recipe", "check_recipe_stock"):
            assert required == ["name"]
        elif name == "edit_draft":
            assert required == ["op"]
    edit = tools.EDIT_DRAFT_SCHEMA["function"]["parameters"]["properties"]
    assert edit["op"]["enum"] == ["set_header", "add_line", "update_line", "remove_line"]
    assert edit["kind"]["enum"] == ["fermentables", "hops", "yeasts", "miscs"]


# --------------------------------------------------------------- executor ---

def test_execute_inventory(tmp: Path) -> None:
    path = tmp / "brew.db"
    seed(path)
    out = tools.execute("search_my_data", {"scope": "inventory"}, db_path=path)
    assert out.startswith("<user_data>") and out.rstrip().endswith("</user_data>")
    assert "Citra (US) (425 g" in out and "not tracked" not in out
    # scoped search filters by name tokens
    out = tools.execute(
        "search_my_data", {"scope": "inventory", "query": "citra"}, db_path=path)
    assert "Citra (US)" in out


def test_execute_recipes_and_errors(tmp: Path) -> None:
    path = tmp / "brew.db"
    seed(path)
    out = tools.execute("search_my_data", {"scope": "recipes"}, db_path=path)
    assert "House IPA" in out
    out = tools.execute("get_my_recipe", {"name": "house"}, db_path=path)
    assert "House IPA" in out and "Citra 50 g" in out
    out = tools.execute("get_my_recipe", {"name": "nosuch"}, db_path=path)
    assert "no recipe named" in out
    out = tools.execute("check_recipe_stock", {"name": "house"}, db_path=path)
    assert "House IPA" in out and "inventory" in out
    # unknown tool -> error text naming the available tools
    out = tools.execute("sync_brewfather", {}, db_path=path)
    assert "error: unknown tool" in out and "search_my_data" in out
    # unknown scope -> error text
    out = tools.execute("search_my_data", {"scope": "batches"}, db_path=path)
    assert "error:" in out and "or 'recipes'" in out
    # missing args / bad types -> error text, never an exception
    out = tools.execute("get_my_recipe", {"name": None}, db_path=path)
    assert "error:" in out
    out = tools.execute("get_my_recipe", None, db_path=path)
    assert "error:" in out
    # a missing DB is text ("sync first"), not a crash
    out = tools.execute("get_my_recipe", {"name": "x"}, db_path=tmp / "none.db")
    assert "error:" in out and "sync" in out
    # these read tools never hard-delete or modify synced records
    with db.connect(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM recipes").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM inventory_items").fetchone()[0] == 1


def test_execute_edit_draft_persists_validated_changes(tmp: Path) -> None:
    path = tmp / "brew.db"
    seed(path)
    draft_id = seed_draft(path)
    calls = [
        ({"op": "set_header", "field": "name", "value": "Chat [2] IPA"}, "changed header name"),
        ({"op": "add_line", "kind": "hops", "name": "Citra"}, "added hops line: Citra"),
        ({"op": "update_line", "kind": "hops", "name": "Citra",
          "field": "amount", "value": "100 g"}, "100 g"),
        ({"op": "remove_line", "kind": "hops", "name": "Cascade"}, "removed hops line: Cascade"),
    ]
    for args, expected in calls:
        out = tools.execute("edit_draft", args, db_path=path, draft_id=draft_id)
        assert out.startswith("<user_data>\nchange: "), out
        assert expected in out and "draft:" in out
        assert tools.applied_change(out)
    assert "[2]" not in out  # tool output neutralizes citation-shaped user text
    with db.connect(path) as conn:
        row = repository.get_draft(conn, draft_id)
        spec = json.loads(row["spec_json"])
        ops = json.loads(row["ops_log"])
        assert spec["name"] == "Chat [2] IPA"
        assert [(line["name"], line["amount"], line["unit"]) for line in spec["hops"]] == [
            ("Citra", 100.0, "g"),
        ]
        assert row["status"] == "validated" and len(ops) == 4
        assert [entry["op"] for entry in ops] == [
            "set_header", "add_line", "update_line", "remove_line",
        ]
        # Local draft edits do not touch synced data or the remote-write audit.
        assert conn.execute("SELECT COUNT(*) FROM recipes").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM inventory_items").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM write_audit").fetchone()[0] == 0
        before_spec, before_log = row["spec_json"], row["ops_log"]
    out = tools.execute(
        "edit_draft", {"op": "update_line", "kind": "hops", "name": "Missing",
                       "field": "amount", "value": "1 g"},
        db_path=path, draft_id=draft_id,
    )
    assert out.startswith("<user_data>\nerror:") and "Citra" in out
    with db.connect(path) as conn:
        row = repository.get_draft(conn, draft_id)
        assert row["spec_json"] == before_spec and row["ops_log"] == before_log


def test_execute_edit_draft_guards(tmp: Path) -> None:
    path = tmp / "brew.db"
    seed(path)
    draft_id = seed_draft(path, status="validated")
    args = {"op": "set_header", "field": "name", "value": "Changed"}
    out = tools.execute("edit_draft", args, db_path=path)
    assert "error: no active local draft" in out
    out = tools.execute("edit_draft", args, db_path=path, draft_id=999)
    assert "error: active draft not found" in out
    with db.connect(path) as conn:
        original = repository.get_draft(conn, draft_id)["spec_json"]
        repository.update_draft(conn, draft_id, status="created", brewfather_id="bf_1")
    out = tools.execute("edit_draft", args, db_path=path, draft_id=draft_id)
    assert "already created" in out
    with db.connect(path) as conn:
        repository.update_draft(conn, draft_id, status="validated", brewfather_id="pending")
    out = tools.execute("edit_draft", args, db_path=path, draft_id=draft_id)
    assert "in progress" in out
    with db.connect(path) as conn:
        row = repository.get_draft(conn, draft_id)
        assert row["spec_json"] == original and row["ops_log"] is None
    out = tools.execute("edit_draft", args, db_path=tmp / "missing.db", draft_id=draft_id)
    assert "error:" in out and "sync" in out


# ------------------------------------------------------------------- loop ---

def test_loop_disabled_integration(tmp: Path) -> None:
    path = tmp / "brew.db"
    seed(path)
    cfg = dict(DISABLED_CFG, user_db=str(path))
    fake = FakeLLM([AIMessage(content="done")])
    original = loop._get_llm
    loop._get_llm = lambda m, t: fake
    try:
        result = loop.run("What hops do I have?", [], docs=[], model="m:1",
                          temperature=None,
                          personal_text="<user_data>x</user_data>", cfg=cfg)
    finally:
        loop._get_llm = original
    assert fake.bound == []  # integration disabled -> no tool schemas bound
    assert result.tools_used is False and result.degraded is False


def test_loop_prefetch_only_when_unsupported(tmp: Path) -> None:
    path = tmp / "brew.db"
    seed(path)
    cfg = dict(ENABLED_CFG, user_db=str(path), models={"m:1": {"supports_tools": False}})
    fake = FakeLLM([])
    original = loop._get_llm
    loop._get_llm = lambda m, t: fake
    try:
        result = loop.run("What hops do I have?", [], docs=[], model="m:1",
                          temperature=None,
                          personal_text="<user_data>x</user_data>", cfg=cfg)
    finally:
        loop._get_llm = original
    assert fake.bound == []  # unsupported model -> prefetch-only
    assert any("does not advertise tool support" in e for e in result.events)


def test_loop_runs_tools_then_stops(tmp: Path) -> None:
    path = tmp / "brew.db"
    seed(path)
    cfg = dict(ENABLED_CFG, user_db=str(path), models={"m:1": {"supports_tools": True}})
    fake = FakeLLM([
        tool_call("search_my_data", {"scope": "inventory"}, "c1"),
        AIMessage(content="final"),
    ])
    original = loop._get_llm
    loop._get_llm = lambda m, t: fake
    try:
        result = loop.run("What hops do I have?", [], docs=[], model="m:1",
                          temperature=None,
                          personal_text="<user_data>x</user_data>", cfg=cfg)
    finally:
        loop._get_llm = original
    assert result.tools_used is True and result.degraded is False
    assert len(fake.bound) == 2  # one bind per model step; the final stream binds nothing
    assert all(
        {s["function"]["name"] for s in schemas} == {
            "search_my_data", "get_my_recipe", "check_recipe_stock",
        }
        for schemas in fake.bound
    )  # edit_draft is not exposed outside import mode
    tool_messages = [m for m in result.messages if isinstance(m, ToolMessage)]
    assert len(tool_messages) == 1
    assert "Citra (US)" in tool_messages[0].content
    assert any("used tool: search_my_data" in e for e in result.events)


def test_loop_step_cap(tmp: Path) -> None:
    path = tmp / "brew.db"
    seed(path)
    cfg = dict(ENABLED_CFG, user_db=str(path),
               models={"m:1": {"supports_tools": True}},
               agent={"tools": "auto", "max_tool_steps": 2})
    # the model keeps calling tools forever; the loop must stop at 2 steps
    endless = FakeLLM([
        tool_call("search_my_data", {"scope": "inventory"}, "c1"),
        tool_call("search_my_data", {"scope": "recipes"}, "c2"),
        tool_call("search_my_data", {"scope": "inventory"}, "c3"),  # never consumed
    ])
    original = loop._get_llm
    loop._get_llm = lambda m, t: endless
    try:
        result = loop.run("What hops do I have?", [], docs=[], model="m:1",
                          temperature=None,
                          personal_text="<user_data>x</user_data>", cfg=cfg)
    finally:
        loop._get_llm = original
    assert len(endless.bound) == 2  # exactly max_tool_steps model calls
    tool_messages = [m for m in result.messages if isinstance(m, ToolMessage)]
    assert len(tool_messages) == 2
    assert any("stopped after 2 tool steps" in e for e in result.events)


def test_loop_degrades_after_invalid_calls(tmp: Path) -> None:
    path = tmp / "brew.db"
    seed(path)
    cfg = dict(ENABLED_CFG, user_db=str(path),
               models={"m:1": {"supports_tools": True}},
               agent={"tools": "auto", "max_tool_steps": 3})
    # the model insists on a tool that does not exist (a write tool, even):
    # two consecutive invalid steps must disable tools for the session
    stubborn = FakeLLM([
        tool_call("sync_brewfather", {}, "c1"),
        tool_call("create_recipe", {"name": "x"}, "c2"),
    ])
    original = loop._get_llm
    loop._get_llm = lambda m, t: stubborn
    try:
        result = loop.run("What hops do I have?", [], docs=[], model="m:1",
                          temperature=None,
                          personal_text="<user_data>x</user_data>", cfg=cfg)
    finally:
        loop._get_llm = original
    assert result.degraded is True
    assert any("tools disabled" in e for e in result.events)
    tool_messages = [m for m in result.messages if isinstance(m, ToolMessage)]
    assert all("error: unknown tool" in m.content for m in tool_messages)

    # a degraded session skips the tool path entirely on the next question
    next_result = loop.run("What hops do I have?", [], docs=[], model="m:1",
                           temperature=None,
                           personal_text="<user_data>x</user_data>",
                           already_degraded=True, cfg=cfg)
    assert next_result.tools_used is False
    assert any("tools disabled" in e for e in next_result.events)


def test_loop_scripted_draft_edits_and_echoes(tmp: Path) -> None:
    path = tmp / "brew.db"
    seed(path)
    draft_id = seed_draft(path)
    cfg = dict(ENABLED_CFG, user_db=str(path), models={"m:1": {"supports_tools": True}})
    fake = FakeLLM([
        tool_call("edit_draft", {"op": "add_line", "kind": "hops", "name": "Citra"}, "e1"),
        tool_call("edit_draft", {"op": "update_line", "kind": "hops", "name": "Citra",
                                 "field": "amount", "value": "100 g"}, "e2"),
        tool_call("edit_draft", {"op": "remove_line", "kind": "hops", "name": "Cascade"}, "e3"),
        AIMessage(content="final"),
    ])
    original = loop._get_llm
    loop._get_llm = lambda m, t: fake
    try:
        result = loop.run("Use 100 g of Citra instead", [], docs=[], model="m:1",
                          temperature=None, personal_text="<user_data>draft</user_data>",
                          cfg=cfg, draft_id=draft_id)
    finally:
        loop._get_llm = original
    assert result.tools_used and not result.degraded
    assert len(result.changes) == 3
    assert result.changes[0] == "added hops line: Citra (amount not stated)"
    assert any("draft change:" in event for event in result.events)
    tool_messages = [m for m in result.messages if isinstance(m, ToolMessage)]
    assert len(tool_messages) == 3 and all("change:" in m.content for m in tool_messages)
    assert all(
        "edit_draft" in {s["function"]["name"] for s in schemas}
        for schemas in fake.bound
    )
    with db.connect(path) as conn:
        spec = json.loads(repository.get_draft(conn, draft_id)["spec_json"])
        assert [(line["name"], line["amount"]) for line in spec["hops"]] == [("Citra", 100.0)]


def test_execute_noop_edit_returns_no_change(tmp: Path) -> None:
    # set_header / update_line with the CURRENT value: "no change" output
    # instead of a misleading "changed X -> X"; nothing persisted, no
    # recorded change, no refresh trigger for the loop (applied_change None).
    path = tmp / "brew.db"
    seed(path)
    draft_id = seed_draft(path)
    calls = [
        {"op": "set_header", "field": "style", "value": "American IPA"},
        {"op": "update_line", "kind": "hops", "name": "Cascade",
         "field": "amount", "value": "50 g"},
    ]
    for args in calls:
        out = tools.execute("edit_draft", args, db_path=path, draft_id=draft_id)
        assert "no change:" in out, (args, out[:200])
        assert "changed " not in out  # no misleading "changed X -> X" echo
        assert tools.applied_change(out) is None
    with db.connect(path) as conn:
        row = repository.get_draft(conn, draft_id)
        assert json.loads(row["spec_json"]) == draft_spec()  # untouched
        assert row["ops_log"] is None  # no log entries for no-ops


def test_loop_invalid_edits_degrade_without_mutation(tmp: Path) -> None:
    path = tmp / "brew.db"
    seed(path)
    draft_id = seed_draft(path)
    cfg = dict(ENABLED_CFG, user_db=str(path), models={"m:1": {"supports_tools": True}})
    bad_args = {"op": "update_line", "kind": "hops", "name": "Cascade",
                "field": "form", "value": "Dry"}
    fake = FakeLLM([
        tool_call("edit_draft", bad_args, "bad1"),
        tool_call("edit_draft", bad_args, "bad2"),
    ])
    original = loop._get_llm
    loop._get_llm = lambda m, t: fake
    try:
        result = loop.run("invalid edit", [], docs=[], model="m:1", temperature=None,
                          personal_text="<user_data>draft</user_data>",
                          cfg=cfg, draft_id=draft_id)
    finally:
        loop._get_llm = original
    assert result.degraded and result.changes == []
    with db.connect(path) as conn:
        row = repository.get_draft(conn, draft_id)
        assert json.loads(row["spec_json"]) == draft_spec()
        assert row["ops_log"] is None


def test_loop_refresh_after_draft_change(tmp: Path) -> None:
    # The draft changed mid-turn: the callback rebuilds the human turn from
    # the UPDATED draft before the next generation answers it, and the
    # refreshed docs flow back for the sources panel.
    from langchain_core.documents import Document
    from langchain_core.messages import HumanMessage

    path = tmp / "brew.db"
    seed(path)
    draft_id = seed_draft(path)
    cfg = dict(ENABLED_CFG, user_db=str(path), models={"m:1": {"supports_tools": True}})
    fresh_docs = [Document(
        page_content="Light lager guideline prose",
        metadata={"source": "ba/styles/light-lager.md", "title": "Light Lager",
                  "type": "style"},
    )]
    refresh_calls = []

    def refresh():
        refresh_calls.append(True)
        return "<user_data>updated draft</user_data>", fresh_docs

    fake = FakeLLM([
        tool_call("edit_draft", {"op": "set_header", "field": "style",
                                 "value": "Light American Lager"}, "e1"),
        AIMessage(content="review of the updated draft"),
    ])
    original = loop._get_llm
    loop._get_llm = lambda m, t: fake
    try:
        result = loop.run(
            "Change the style to Light American Lager", [], docs=[],
            model="m:1", temperature=None,
            personal_text="<user_data>old draft</user_data>",
            cfg=cfg, draft_id=draft_id, refresh=refresh,
        )
    finally:
        loop._get_llm = original
    assert len(refresh_calls) == 1
    assert result.docs is fresh_docs
    assert "context refreshed after draft change" in result.events
    assert result.final_text == "review of the updated draft"
    # the SECOND generation saw the refreshed context, not the pre-edit one
    assert len(fake.calls) == 2
    human = [m for m in fake.calls[1] if isinstance(m, HumanMessage)][-1]
    assert "updated draft" in human.content
    assert "Light lager guideline prose" in human.content
    assert "old draft" not in human.content
    # the tool exchange survived the rebuild
    assert any(isinstance(m, ToolMessage) for m in fake.calls[1])
    # the caller-facing message list carries the rebuilt human turn too
    final_human = [m for m in result.messages if isinstance(m, HumanMessage)][-1]
    assert "updated draft" in final_human.content


def test_loop_refresh_failure_keeps_context(tmp: Path) -> None:
    # A failing refresh degrades to the pre-edit context; the turn continues.
    path = tmp / "brew.db"
    seed(path)
    draft_id = seed_draft(path)
    cfg = dict(ENABLED_CFG, user_db=str(path), models={"m:1": {"supports_tools": True}})

    def refresh():
        return None

    fake = FakeLLM([
        tool_call("edit_draft", {"op": "set_header", "field": "style",
                                 "value": "Light American Lager"}, "e1"),
        AIMessage(content="final"),
    ])
    original = loop._get_llm
    loop._get_llm = lambda m, t: fake
    try:
        result = loop.run(
            "Change the style", [], docs=[], model="m:1", temperature=None,
            personal_text="<user_data>old draft</user_data>",
            cfg=cfg, draft_id=draft_id, refresh=refresh,
        )
    finally:
        loop._get_llm = original
    assert result.docs is None
    assert not any("refreshed" in event for event in result.events)
    assert result.final_text == "final"
    human = [m for m in fake.calls[1]
             if type(m).__name__ == "HumanMessage"][-1]
    assert "old draft" in human.content


def test_loop_no_change_no_refresh(tmp: Path) -> None:
    # Read-only tool steps never trigger the refresh callback.
    path = tmp / "brew.db"
    seed(path)
    cfg = dict(ENABLED_CFG, user_db=str(path), models={"m:1": {"supports_tools": True}})
    refresh_calls = []

    def refresh():
        refresh_calls.append(True)
        return None

    fake = FakeLLM([
        tool_call("search_my_data", {"scope": "hops", "query": "Citra"}),
        AIMessage(content="final"),
    ])
    original = loop._get_llm
    loop._get_llm = lambda m, t: fake
    try:
        result = loop.run("What hops do I have?", [], docs=[], model="m:1",
                          temperature=None, personal_text="<user_data>x</user_data>",
                          cfg=cfg, refresh=refresh)
    finally:
        loop._get_llm = original
    assert refresh_calls == []
    assert result.final_text == "final"


def test_loop_no_tool_call_reuses_response(tmp: Path) -> None:
    path = tmp / "brew.db"
    seed(path)
    cfg = dict(ENABLED_CFG, user_db=str(path), models={"m:1": {"supports_tools": True}})
    # One bound-tools invoke returns the finished answer with no tool calls:
    # the caller must reuse it instead of generating a second completion over
    # a message list that now ends with a completed assistant turn (a fresh
    # completion is a continuation request -> refusal echoes / phantom edits).
    fake = FakeLLM([AIMessage(content="Here is my review of the draft.")])
    original = loop._get_llm
    loop._get_llm = lambda m, t: fake
    try:
        result = loop.run("Review the draft", [], docs=[], model="m:1",
                          temperature=None,
                          personal_text="<user_data>x</user_data>", cfg=cfg)
    finally:
        loop._get_llm = original
    assert result.final_text == "Here is my review of the draft."
    assert len(fake.bound) == 1  # exactly one generation — no re-ask
    assert result.tools_used is False and result.degraded is False


def test_loop_tool_path_reuses_post_tool_answer(tmp: Path) -> None:
    path = tmp / "brew.db"
    seed(path)
    cfg = dict(ENABLED_CFG, user_db=str(path), models={"m:1": {"supports_tools": True}})
    fake = FakeLLM([
        tool_call("search_my_data", {"scope": "inventory"}, "c1"),
        AIMessage(content="final"),
    ])
    original = loop._get_llm
    loop._get_llm = lambda m, t: fake
    try:
        result = loop.run("What hops do I have?", [], docs=[], model="m:1",
                          temperature=None,
                          personal_text="<user_data>x</user_data>", cfg=cfg)
    finally:
        loop._get_llm = original
    assert result.final_text == "final"
    assert len(fake.bound) == 2  # tool step + answering step, nothing more


def test_loop_early_returns_still_stream(tmp: Path) -> None:
    """No loop invoke happened -> the caller must stream normally."""
    path = tmp / "brew.db"
    seed(path)
    cfg = dict(DISABLED_CFG, user_db=str(path))
    fake = FakeLLM([AIMessage(content="done")])
    original = loop._get_llm
    loop._get_llm = lambda m, t: fake
    try:
        result = loop.run("What hops do I have?", [], docs=[], model="m:1",
                          temperature=None,
                          personal_text="<user_data>x</user_data>", cfg=cfg)
    finally:
        loop._get_llm = original
    assert result.final_text is None


def main() -> None:
    test_schema_safety()
    print("PASS: 3 remote-read tools + validated local edit; flat args; no remote write tool")
    with tempfile.TemporaryDirectory() as t:
        test_execute_inventory(Path(t))
    print("PASS: inventory search returns wrapped compact text with amounts")
    with tempfile.TemporaryDirectory() as t:
        test_execute_recipes_and_errors(Path(t))
    print("PASS: recipe lookup/stock render; unknown tool/scope/args/missing DB are error text; read-only")
    with tempfile.TemporaryDirectory() as t:
        test_execute_edit_draft_persists_validated_changes(Path(t))
    print("PASS: edit_draft persists add/update/remove/header edits + ops log without remote/audit changes")
    with tempfile.TemporaryDirectory() as t:
        test_execute_edit_draft_guards(Path(t))
    print("PASS: edit_draft rejects missing/created/pending drafts and missing DB with error text")
    with tempfile.TemporaryDirectory() as t:
        test_loop_disabled_integration(Path(t))
    print("PASS: integration disabled -> no tool schemas bound")
    with tempfile.TemporaryDirectory() as t:
        test_loop_prefetch_only_when_unsupported(Path(t))
    print("PASS: model without tool support -> prefetch-only with visible warning")
    with tempfile.TemporaryDirectory() as t:
        test_loop_runs_tools_then_stops(Path(t))
    print("PASS: tool call executed once, output wrapped, events recorded")
    with tempfile.TemporaryDirectory() as t:
        test_loop_step_cap(Path(t))
    print("PASS: loop stops at max_tool_steps even when the model keeps calling")
    with tempfile.TemporaryDirectory() as t:
        test_loop_degrades_after_invalid_calls(Path(t))
    print("PASS: two consecutive invalid steps degrade the session (write attempts included)")
    with tempfile.TemporaryDirectory() as t:
        test_loop_scripted_draft_edits_and_echoes(Path(t))
    print("PASS: scripted add/update/remove edit the active draft and emit deterministic echoes")
    with tempfile.TemporaryDirectory() as t:
        test_loop_invalid_edits_degrade_without_mutation(Path(t))
    print("PASS: repeated invalid edit steps degrade without changing spec or ops log")
    with tempfile.TemporaryDirectory() as t:
        test_execute_noop_edit_returns_no_change(Path(t))
    print("PASS: no-op edit answers 'no change' without persisting or recording")
    with tempfile.TemporaryDirectory() as t:
        test_loop_refresh_after_draft_change(Path(t))
    print("PASS: applied draft change rebuilds the human turn before the final generation")
    with tempfile.TemporaryDirectory() as t:
        test_loop_refresh_failure_keeps_context(Path(t))
    print("PASS: failing refresh keeps the pre-edit context and the turn continues")
    with tempfile.TemporaryDirectory() as t:
        test_loop_no_change_no_refresh(Path(t))
    print("PASS: read-only tool steps never trigger the context refresh")
    with tempfile.TemporaryDirectory() as t:
        test_loop_no_tool_call_reuses_response(Path(t))
    print("PASS: no-tool-call response is reused as the final answer (no second generation)")
    with tempfile.TemporaryDirectory() as t:
        test_loop_tool_path_reuses_post_tool_answer(Path(t))
    print("PASS: post-tool answer is reused as the final answer (two generations total)")
    with tempfile.TemporaryDirectory() as t:
        test_loop_early_returns_still_stream(Path(t))
    print("PASS: early return without a loop invoke leaves streaming to the caller")


if __name__ == "__main__":
    main()
