"""Offline routing and shared-create tests for conversational import.

Run: .venv\\Scripts\\python.exe tests\test_import_flow.py
"""
import copy
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from personal import db, repository  # noqa: E402
from personal.extract import ExtractError  # noqa: E402
from personal import import_context  # noqa: E402
from ui import chat_import, create_widget  # noqa: E402

CFG = {
    "model": "default:1", "temperature": 0.3, "num_ctx": 8192, "reasoning": False,
    "integrations": {"brewfather": {"enabled": True, "sync": {"warn_after_minutes": 1440}}},
    "agent": {"import_context_max_chars": 6000},
}
RECIPE = """House IPA
5 kg Pale Ale malt
50 g Cascade hops, 60 min
1 pkg US-05 yeast
OG 1.060 FG 1.012 IBU 55
Mash at 66 C for 60 min, sparge, boil for 60 min.
Chill, pitch the yeast and ferment for 14 days, then package.
What do you think about this recipe?"""


def spec() -> dict:
    return {
        "name": "Chat IPA", "style": "American IPA", "type": "All Grain",
        "batch_size_l": 19.0, "boil_time_min": 60.0, "efficiency_pct": 72.0,
        "og": 1.06, "fg": 1.012,
        "fermentables": [{"name": "Pale Ale", "amount": 5.0, "unit": "kg"}],
        "hops": [{"name": "Cascade", "amount": 50.0, "unit": "g"}],
        "yeasts": [{"name": "US-05", "amount": 1.0, "unit": "pkg"}],
        "miscs": [], "boil": {"duration_min": 60.0}, "missing_fields": [],
    }


def cfg_for(path: Path, enabled: bool = True) -> dict:
    return copy.deepcopy(CFG) | {
        "user_db": str(path),
        "integrations": {"brewfather": {"enabled": enabled,
                                        "sync": {"warn_after_minutes": 1440}}},
    }


def seed(path: Path, status: str = "draft") -> int:
    with db.connect(path, create=True) as conn:
        db.init_db(conn)
        return repository.create_draft(
            conn, source_kind="paste", source_ref=None,
            source_text=RECIPE, spec=spec(), status=status,
        )


def row_for(path: Path, draft_id: int):
    with db.connect(path) as conn:
        return repository.get_draft(conn, draft_id)


def test_route_matrix(tmp: Path) -> None:
    path = tmp / "brew.db"
    draft_id = seed(path)
    draft = row_for(path, draft_id)
    assert chat_import.route(RECIPE + "\nimport this", None, True) == "import_start"
    assert chat_import.route(RECIPE, None, True) == "discussion"
    assert chat_import.route(RECIPE + "\nimport this", None, False) == "discussion"
    assert chat_import.route("which yeast should I use?", draft, True) == "import_conversation"
    assert chat_import.route("create it in Brewfather", draft, True) == "create"
    assert chat_import.route(RECIPE + "\nadd this recipe to Brewfather", draft, True) == "create"
    assert chat_import.route(RECIPE + "\nadd this recipe to Brewfather", None, True) == "import_start"
    assert chat_import.route("create it in Brewfather", None, True) == "create_no_draft"
    assert chat_import.route("Tell me about Cascade", None, True) == "normal"
    with db.connect(path) as conn:
        repository.update_draft(conn, draft_id, status="created", brewfather_id="bf_1")
    created = row_for(path, draft_id)
    assert chat_import.route("create it in Brewfather", created, True) == "create"
    assert chat_import.route("another brewing question", created, True) == "normal"


def test_import_start_creates_draft_and_context(tmp: Path) -> None:
    path = tmp / "new.db"
    calls = []
    def fake_extract(text, cfg=None, model=None):
        calls.append((text, cfg, model))
        return spec()
    draft_id, ctx = chat_import.import_start(
        RECIPE + "\nimport this", cfg_for(path), model="selected:1",
        extract_fn=fake_extract,
    )
    assert calls[0][2] == "selected:1"
    row = row_for(path, draft_id)
    assert row["status"] == "draft" and row["source_text"].endswith("import this")
    assert json.loads(row["spec_json"])["name"] == "Chat IPA"
    assert ctx.intent == "import" and "no inventory synced" in ctx.text


def test_import_start_failure_and_disabled_create_no_draft(tmp: Path) -> None:
    path = tmp / "failure.db"
    def fail(text, cfg=None, model=None):
        raise ExtractError("bad JSON")
    try:
        chat_import.import_start(RECIPE, cfg_for(path), extract_fn=fail)
    except ExtractError:
        pass
    else:
        raise AssertionError("extraction failure must propagate to the friendly UI wrapper")
    assert not path.exists()  # extraction happens before DB creation
    called = []
    try:
        chat_import.import_start(
            RECIPE, cfg_for(path, enabled=False),
            extract_fn=lambda *args, **kwargs: called.append(args),
        )
    except chat_import.ImportUnavailable as exc:
        assert "Connect Brewfather" in str(exc)
    else:
        raise AssertionError("disabled integration must not start import")
    assert not called and not path.exists()


def test_prepare_create_exact_payload_and_states(tmp: Path) -> None:
    path = tmp / "create.db"
    draft_id = seed(path, status="validated")
    prepared = chat_import.prepare_create(cfg_for(path), draft_id)
    assert prepared.preview is not None
    assert prepared.preview["payload"] == create_widget.build_payload(spec())
    assert prepared.preview["payload"]["hops"][0]["amount"] == 50.0
    assert "Review the current local draft" in prepared.message
    assert "Chat IPA" in prepared.message and "Cascade" in prepared.message

    with db.connect(path) as conn:
        invalid = spec()
        invalid["name"] = None
        repository.update_draft(conn, draft_id, spec=invalid)
    invalid_turn = chat_import.prepare_create(cfg_for(path), draft_id)
    assert invalid_turn.preview is None and "recipe name is missing" in invalid_turn.message
    with db.connect(path) as conn:
        invalid_amount = spec()
        invalid_amount["hops"][0]["amount"] = "many"
        repository.update_draft(conn, draft_id, spec=invalid_amount)
    invalid_amount_turn = chat_import.prepare_create(cfg_for(path), draft_id)
    assert invalid_amount_turn.preview is None
    assert "hops Cascade amount" in invalid_amount_turn.message

    disconnected = chat_import.prepare_create(cfg_for(path, enabled=False), draft_id)
    assert disconnected.preview is None and "not connected" in disconnected.message
    with db.connect(path) as conn:
        repository.update_draft(conn, draft_id, brewfather_id="pending")
    pending = chat_import.prepare_create(cfg_for(path), draft_id)
    assert pending.preview is None and "already in progress" in pending.message
    with db.connect(path) as conn:
        repository.update_draft(conn, draft_id, brewfather_id=None)
        repository.update_draft(conn, draft_id, spec=spec(), status="created",
                                brewfather_id="bf_done")
    created = chat_import.prepare_create(cfg_for(path), draft_id)
    assert created.preview is None and "bf_done" in created.message and "doing nothing" in created.message
    missing = chat_import.prepare_create(cfg_for(path), None)
    assert missing.preview is None and "First import a recipe" in missing.message


def test_discussion_memory_is_bounded_and_yields() -> None:
    state = {}
    chat_import.remember_discussion(state, RECIPE)
    assert chat_import.take_discussed_recipe(state, "follow-up 1", personal_intent=False) == RECIPE
    assert chat_import.take_discussed_recipe(state, "follow-up 2", personal_intent=False) == RECIPE
    assert chat_import.take_discussed_recipe(state, "third", personal_intent=False) is None
    assert "discussed_recipe" not in state  # bounded, then cleared

    chat_import.remember_discussion(state, RECIPE)
    assert chat_import.take_discussed_recipe(
        state, "What hops do I have?", personal_intent=True) is None
    assert "discussed_recipe" not in state  # personal topic takes over immediately

    chat_import.remember_discussion(state, RECIPE)
    assert chat_import.take_discussed_recipe(
        state, RECIPE + "\nand another thought", personal_intent=False) is None
    assert "discussed_recipe" not in state  # a new paste replaces the old one


class FakeStreamlit:
    def __init__(self):
        self.code_blocks = []
        self.captions = []
        self.errors = []
        self.buttons = []

    def button(self, label, **kwargs):
        self.buttons.append((label, kwargs.get("disabled", False)))
        return label.startswith("Confirm")

    def checkbox(self, label, **kwargs):
        return True

    def code(self, text, language=None):
        self.code_blocks.append(text)

    def caption(self, text):
        self.captions.append(text)

    def expander(self, label, expanded=False):
        class Context:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
        return Context()

    def success(self, text):
        pass

    def error(self, text):
        self.errors.append(text)

    def rerun(self):
        raise AssertionError("fake failed create must not rerun")


def test_shared_widget_previews_and_confirms_without_llm_or_network(tmp: Path) -> None:
    path = tmp / "widget.db"
    draft_id = seed(path, status="validated")
    draft = row_for(path, draft_id)
    fake_st = FakeStreamlit()
    original_st = create_widget.st
    original_create = create_widget.create_draft_in_brewfather
    calls = []
    def fake_create(draft_id_arg, settings, cfg=None, expected_payload=None):
        calls.append((draft_id_arg, expected_payload))
        return False, "no network in offline test"
    settings = {
        "enabled": True, "allow_writes": True,
        "user_id_env": "TEST_IMPORT_USER", "api_key_env": "TEST_IMPORT_KEY",
    }
    os.environ["TEST_IMPORT_USER"] = "user123"
    os.environ["TEST_IMPORT_KEY"] = "secret"
    create_widget.st = fake_st
    create_widget.create_draft_in_brewfather = fake_create
    try:
        create_widget.render(settings, spec(), draft, cfg=cfg_for(path), surface="chat")
    finally:
        create_widget.st = original_st
        create_widget.create_draft_in_brewfather = original_create
    assert len(fake_st.code_blocks) == 1
    assert json.loads(fake_st.code_blocks[0]) == create_widget.build_payload(spec())
    assert calls == [(draft_id, create_widget.build_payload(spec()))]
    assert fake_st.errors == ["no network in offline test"]


def test_shared_widget_disabled_states(tmp: Path) -> None:
    path = tmp / "gates.db"
    draft_id = seed(path, status="validated")
    draft = row_for(path, draft_id)
    fake_st = FakeStreamlit()
    original_st = create_widget.st
    create_widget.st = fake_st
    try:
        create_widget.render(
            {"enabled": True, "allow_writes": False}, spec(), draft,
            cfg=cfg_for(path), surface="tab",
        )
        assert fake_st.code_blocks == []  # no preview / confirm when writes are off
        assert fake_st.buttons[-1][1] is True  # disabled
        assert any("allow_writes: false" in caption for caption in fake_st.captions)

        create_widget.render(
            {"enabled": True, "allow_writes": True,
             "user_id_env": "TEST_MISSING_USER", "api_key_env": "TEST_MISSING_KEY"},
            spec(), draft, cfg=cfg_for(path), surface="tab",
        )
        assert fake_st.code_blocks == []
        assert fake_st.buttons[-1][1] is True
        assert any("credentials missing" in caption for caption in fake_st.captions)

        invalid = spec()
        invalid["name"] = None
        create_widget.render(
            {"enabled": True, "allow_writes": True}, invalid, draft,
            cfg=cfg_for(path), surface="tab",
        )
        assert fake_st.code_blocks == []
        assert any("recipe name is missing" in caption for caption in fake_st.captions)
    finally:
        create_widget.st = original_st


def test_compact_recipe_request_avoids_duplication() -> None:
    short = "How does this recipe look?"
    assert chat_import.compact_recipe_request(short) == short
    long_question = RECIPE * 5 + "\nWhat do you think about the hop schedule?"
    assert chat_import.compact_recipe_request(long_question) == \
        "What do you think about the hop schedule?"
    long_amount_tail = ("x" * 900) + "\n50 g Cascade"
    assert chat_import.compact_recipe_request(long_amount_tail).startswith(
        "Discuss the pasted recipe")
    assert chat_import.compact_recipe_request(
        long_amount_tail, import_review=True).startswith("Review the imported local draft")


def test_import_review_request_and_draft_prefix() -> None:
    # The import-start question asks for review only; the recipe itself is
    # never left to the model.
    assert "Do not repeat the recipe" in chat_import.IMPORT_REVIEW_REQUEST
    # The deterministic opener shows the complete saved draft: header,
    # every ingredient line, and the extracted process plan.
    prefix = import_context.draft_reply_prefix(spec())
    assert "Saved as a local draft" in prefix
    assert "draft: Chat IPA" in prefix
    assert "- fermentables: Pale Ale \u2014 5 kg" in prefix
    assert "- hops: Cascade \u2014 50 g" in prefix
    assert "- yeasts: US-05 \u2014 1 pkg" in prefix
    assert "Extracted process plan" in prefix
    assert "Mash" in prefix and "not stated" in prefix
    # An empty spec must not crash (extraction failure fallback path).
    empty = import_context.draft_reply_prefix({})
    assert "draft: not stated" in empty


def test_selected_model_extraction_precedence() -> None:
    import langchain_ollama
    from personal import extract
    original = langchain_ollama.ChatOllama
    built = []
    class FakeChat:
        def __init__(self, **kwargs):
            built.append(kwargs)
    langchain_ollama.ChatOllama = FakeChat
    try:
        extract._make_llm(CFG, extract.INTAKE_DEFAULTS, selected_model="selected:1")
        extract._make_llm(CFG, extract.INTAKE_DEFAULTS | {"model": "pinned:1"},
                          selected_model="selected:1")
    finally:
        langchain_ollama.ChatOllama = original
    assert built[0]["model"] == "selected:1"
    assert built[1]["model"] == "pinned:1"  # explicit intake pin wins


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        test_route_matrix(Path(tmp))
    print("PASS: deterministic import/discussion/conversation/create/no-draft route matrix")
    with tempfile.TemporaryDirectory() as tmp:
        test_import_start_creates_draft_and_context(Path(tmp))
    print("PASS: import start uses selected model, creates DB draft, and yields fresh import context")
    with tempfile.TemporaryDirectory() as tmp:
        test_import_start_failure_and_disabled_create_no_draft(Path(tmp))
    print("PASS: extraction failure/disabled integration create no draft and call no extractor")
    with tempfile.TemporaryDirectory() as tmp:
        test_prepare_create_exact_payload_and_states(Path(tmp))
    print("PASS: deterministic create shows exact payload; invalid/disconnected/created/no-draft states")
    with tempfile.TemporaryDirectory() as tmp:
        test_shared_widget_previews_and_confirms_without_llm_or_network(Path(tmp))
    print("PASS: shared widget renders exact JSON + confirm and passes the reviewed payload to UI create")
    with tempfile.TemporaryDirectory() as tmp:
        test_shared_widget_disabled_states(Path(tmp))
    print("PASS: shared widget disables preview/confirm for writes, credentials, or invalid draft")
    test_discussion_memory_is_bounded_and_yields()
    print("PASS: discussed recipe memory is bounded and clears for personal topics/new pastes")
    test_compact_recipe_request_avoids_duplication()
    print("PASS: long pastes compact to the user's question instead of duplicating in the prompt")
    test_import_review_request_and_draft_prefix()
    print("PASS: import review asks review-only and the opener renders the full draft deterministically")
    test_selected_model_extraction_precedence()
    print("PASS: extraction honors selected chat model unless intake.model explicitly pins one")


if __name__ == "__main__":
    main()
