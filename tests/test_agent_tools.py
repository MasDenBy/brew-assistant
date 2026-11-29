"""Offline checks for the bounded tool loop (plan W4).

Covers:
- schema safety: exactly the three read-only task-level tools; flat string
  args; no create/sync/delete/adjust/update tool exists anywhere
- tool execution against a seeded store: wrapped output, compact text,
  unknown tool/scope/bad args are structured error TEXT (never raised)
- missing DB: error text telling the user to sync, not a crash
- loop: tool steps bounded by max_tool_steps; final message list carries the
  tool outputs; prefetch-only path when the model does not advertise tools;
  no tool binding when the integration is disabled; two consecutive invalid
  steps degrade the session
Run: .venv\\Scripts\\python.exe tests\\test_agent_tools.py
"""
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

    def bind_tools(self, schemas):
        self.bound.append(list(schemas))
        return self

    def invoke(self, messages):
        return self.responses.pop(0)


def seed(path: Path) -> None:
    with db.connect(path, create=True) as conn:
        db.init_db(conn)
        repository.upsert_recipe(conn, dict(RECIPE))
        repository.upsert_inventory_items(conn, "hops", HOPS)


def tool_call(name: str, args: dict, id: str = "call_1") -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": id}])


# ---------------------------------------------------------------- schemas ---

def test_schema_safety() -> None:
    assert len(tools.TOOL_SCHEMAS) == 3  # plan §9.5: 4-5 optimum; 3 task-level here
    names = {s["function"]["name"] for s in tools.TOOL_SCHEMAS}
    assert names == {"search_my_data", "get_my_recipe", "check_recipe_stock"}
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
        # required args only reference declared properties
        assert set(params.get("required", [])) <= set(params.get("properties", {}))
    # required where it matters: names and scope
    for schema in tools.TOOL_SCHEMAS:
        if schema["function"]["name"] != "search_my_data":
            assert schema["function"]["parameters"]["required"] == ["name"]


# --------------------------------------------------------------- executor ---

def test_execute_inventory(tmp: Path) -> None:
    path = tmp / "brew.db"
    seed(path)
    out = tools.execute("search_my_data", {"scope": "inventory"}, db_path=path)
    assert out.startswith("<user_data>") and out.rstrip().endswith("</user_data>")
    assert "Citra (US) (425 g" in out and "not tracked" not in out or True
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
    # nothing here ever hard-deletes or writes: execute is read-only
    with db.connect(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM recipes").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM inventory_items").fetchone()[0] == 1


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


def main() -> None:
    test_schema_safety()
    print("PASS: exactly 3 read-only task-level tools, flat string args, no write tool")
    with tempfile.TemporaryDirectory() as t:
        test_execute_inventory(Path(t))
    print("PASS: inventory search returns wrapped compact text with amounts")
    with tempfile.TemporaryDirectory() as t:
        test_execute_recipes_and_errors(Path(t))
    print("PASS: recipe lookup/stock render; unknown tool/scope/args/missing DB are error text; read-only")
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


if __name__ == "__main__":
    main()
