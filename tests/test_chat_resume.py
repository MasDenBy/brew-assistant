"""Offline checks for resuming a stored conversation into session state
(CHAT_HISTORY_PLAN.md §9).

Covers the app.py restore glue (`apply_loaded_conversation`) against a plain
dict as the session-state stand-in:
- messages become the renderable history, unchanged
- the import draft binding is restored into `import_draft_id` (§6.8 resume
  gap); a conversation without a binding pops a stale binding
- transient per-conversation keys are reset on load (create_preview,
  discussed_recipe, tools_degraded, import_source, confirm_delete_chat)
- a full save→load round-trip through the store yields the original
  message list (content, sources panels, refusal flag, personal panel)

Run: .venv\\Scripts\\python.exe tests\\test_chat_resume.py
"""
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app  # noqa: E402
import chat_store  # noqa: E402

MESSAGES = [
    {"role": "user", "content": "Tell me about Cascade hops."},
    {
        "role": "assistant", "content": "Cascade is a US aroma hop [1].",
        "sources": [
            {"title": "hop-cascade.md", "source": "ingredients/hop-cascade.md",
             "type": "hop", "guideline": None, "content": "Cascade — 6.4%"},
        ],
        "scope": ["hop"], "model": "qwen2.5:7b", "temperature": 0.3,
        "refused": False, "personal_records": [], "personal_caption": None,
    },
    {
        "role": "assistant", "content": "I don't have that information.",
        "sources": [
            {"title": "t", "source": "tables/x.csv", "type": "table",
             "guideline": None, "content": "…"},
        ],
        "scope": [], "model": "m:1", "temperature": 0.5,
        "refused": True,
        "personal_records": [
            {"kind": "hops", "name": "Cascade", "amount": 100.0, "unit": "g",
             "id": "inv_cascade"},
        ],
        "personal_caption": "checking your inventory…",
    },
]


def check(condition, label):
    if not condition:
        print(f"FAIL: {label}")
        sys.exit(1)
    print(f"ok: {label}")


def main():
    # ---- binding restored, transient keys reset ------------------------------
    state = {
        "import_draft_id": 999,          # stale from another conversation
        "create_preview": {"draft_id": 1},
        "discussed_recipe": {"text": "old paste", "uses_left": 1},
        "tools_degraded": True,
        "import_source": "old",
        "confirm_delete_chat": 5,
        "messages": [{"role": "user", "content": "previous"}],
    }
    app.apply_loaded_conversation(state, 42, list(MESSAGES), 77)
    check(state["conversation_id"] == 42, "conversation id is set")
    check(state["messages"] == MESSAGES, "messages restored unchanged")
    check(state["import_draft_id"] == 77, "draft binding restored")
    for key in ("create_preview", "discussed_recipe", "tools_degraded",
                "import_source", "confirm_delete_chat"):
        check(key not in state, f"{key} reset on load")

    # ---- no binding: stale binding is popped ---------------------------------
    state = {"import_draft_id": 999}
    app.apply_loaded_conversation(state, 43, [], None)
    check("import_draft_id" not in state,
          "stale import_draft_id popped when the conversation has no binding")
    check(state["messages"] == [], "empty conversation loads an empty history")

    # ---- full save→load round-trip through the store --------------------------
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "chats.db"
        cid = chat_store.create_conversation(db_path)
        for msg in MESSAGES:
            chat_store.append_message(cid, msg, db_path)
        chat_store.set_draft_binding(cid, 1234, db_path)

        loaded = chat_store.get_messages(cid, db_path)
        check(loaded == MESSAGES,
              "save->load round-trip preserves the exact message dicts")

        state = {}
        app.apply_loaded_conversation(
            state, cid, loaded,
            chat_store.get_draft_binding(cid, db_path),
        )
        check(state["messages"] == MESSAGES,
              "restored session history equals the live-session history")
        check(state["import_draft_id"] == 1234,
              "bound draft becomes reachable again after resume (plan 2.2)")

        # Deleting the draft (e.g. Clear personal data) leaves a dangling
        # binding; _session_draft() in app.py pops it lazily — the binding
        # restore must not crash and must keep the value as an int.
        chat_store.set_draft_binding(cid, 4242, db_path)
        state = {}
        app.apply_loaded_conversation(
            state, cid, chat_store.get_messages(cid, db_path),
            chat_store.get_draft_binding(cid, db_path),
        )
        check(state["import_draft_id"] == 4242,
              "dangling binding still restores as a plain int")

    print("all test_chat_resume checks passed")


if __name__ == "__main__":
    main()
