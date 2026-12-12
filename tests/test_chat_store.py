"""Offline checks for the chat history store (CHAT_HISTORY_PLAN.md §9).

Covers:
- schema creation from an empty file, idempotent re-init, version stamp
- create/append/list/get/delete round-trips
- title auto-set from the first user message (truncated), never overwritten
- draft binding round-trip and clearing
- payload round-trip keeps assistant extras (sources/scope/model/refused/
  personal fields) intact; get_messages returns app.py's exact message shape
- missing parent directory is created; missing DB lists as empty, never raises

Run: .venv\\Scripts\\python.exe tests\\test_chat_store.py
"""
import json
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import chat_store  # noqa: E402

ASSISTANT_MSG = {
    "role": "assistant",
    "content": "Cascade works. **Applied draft changes:**\n- renamed",
    "sources": [
        {"title": "hop-cascade.md", "source": "ingredients/hop-cascade.md",
         "type": "hop", "guideline": None, "content": "Cascade — alpha 6.4%"},
    ],
    "scope": ["hop", "malt"],
    "model": "qwen2.5:7b",
    "temperature": 0.3,
    "refused": False,
    "personal_records": [{"kind": "hops", "name": "Cascade", "amount": 100.0}],
    "personal_caption": "checking your inventory…",
}

REFUSED_MSG = {
    "role": "assistant",
    "content": "I don't have that information.",
    "sources": [{"title": "x", "source": "y", "type": "table", "content": "z"}],
    "scope": [],
    "model": "m:1",
    "temperature": 0.5,
    "refused": True,
    "personal_records": [],
    "personal_caption": None,
}


def check(condition, label):
    if not condition:
        print(f"FAIL: {label}")
        sys.exit(1)
    print(f"ok: {label}")


def main():
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "nested" / "chats.db"

        # ---- creation + schema -------------------------------------------------
        cid = chat_store.create_conversation(db_path)
        check(isinstance(cid, int) and cid > 0, "create_conversation returns an id")
        version = None
        with chat_store.connect(db_path) as conn:
            row = conn.execute(
                "SELECT value FROM meta WHERE key='schema_version'").fetchone()
            version = row["value"] if row else None
        check(version == chat_store.SCHEMA_VERSION, "schema version stamped")
        chat_store.create_conversation(db_path)  # idempotent re-init (2nd connect)
        check(True, "repeated init does not raise")
        # ---- empty conversation ------------------------------------------------
        check(chat_store.get_messages(cid, db_path) == [],
              "empty conversation returns no messages")

        # ---- append + round-trip ----------------------------------------------
        user_msg = {"role": "user", "content": "Tell me about Cascade hops."}
        chat_store.append_message(cid, user_msg, db_path)
        chat_store.append_message(cid, dict(ASSISTANT_MSG), db_path)
        chat_store.append_message(cid, dict(REFUSED_MSG), db_path)

        loaded = chat_store.get_messages(cid, db_path)
        check([m["role"] for m in loaded] == ["user", "assistant", "assistant"],
              "messages load in chat order with roles")
        check(loaded[0] == user_msg, "user message round-trips without extras")
        check(loaded[1] == ASSISTANT_MSG, "assistant extras round-trip intact")
        check(loaded[2] == REFUSED_MSG, "refused row round-trips intact")

        # ---- title -------------------------------------------------------------
        conv = [c for c in chat_store.list_conversations(db_path, limit=10)
                if c["id"] == cid]
        check(len(conv) == 1,
              "list_conversations finds the conversation (re-init added no dupes)")
        check(conv[0]["title"] == "Tell me about Cascade hops.",
              "title auto-set from the first user message")
        long_user = {"role": "user",
                     "content": "x" * 200}
        chat_store.append_message(cid, long_user, db_path)
        conv = chat_store.list_conversations(db_path)
        check(conv[0]["title"] == "Tell me about Cascade hops.",
              "title is NOT overwritten by later user messages")
        check(len(long_user["content"]) > chat_store.MAX_TITLE_CHARS,
              "long-title fixture is actually long")
        cid2 = chat_store.create_conversation(db_path)
        chat_store.append_message(cid2, long_user, db_path)
        title2 = chat_store.list_conversations(db_path)[0]["title"]
        check(
            len(title2) == chat_store.MAX_TITLE_CHARS and title2.endswith("…"),
            "long first message truncates to the cap with an ellipsis",
        )
        cid3 = chat_store.create_conversation(db_path)
        chat_store.append_message(cid3, {"role": "assistant", "content": "hi"},
                                  db_path)
        check(chat_store.list_conversations(db_path)[0]["title"]
              == "Untitled chat",
              "conversation without a user message stays untitled")

        # ---- draft binding ------------------------------------------------------
        check(chat_store.get_draft_binding(cid, db_path) is None,
              "fresh conversation has no draft binding")
        chat_store.set_draft_binding(cid, 77, db_path)
        check(chat_store.get_draft_binding(cid, db_path) == 77,
              "draft binding round-trips")
        chat_store.set_draft_binding(cid, None, db_path)
        check(chat_store.get_draft_binding(cid, db_path) is None,
              "draft binding clears with None")

        # ---- ordering: newest first --------------------------------------------
        ids = [c["id"] for c in chat_store.list_conversations(db_path)]
        check(ids[0] == cid3, "list is newest-first (latest updated_at)")

        # ---- delete cascades ----------------------------------------------------
        chat_store.delete_conversation(cid, db_path)
        remaining = {c["id"] for c in chat_store.list_conversations(db_path)}
        check(cid not in remaining, "deleted conversation leaves the list")
        check(chat_store.get_messages(cid, db_path) == [],
              "deleted conversation has no messages (cascade)")
        check(chat_store.get_draft_binding(cid, db_path) is None,
              "deleted conversation has no binding")

        # ---- missing db behaviors -----------------------------------------------
        missing = Path(tmp) / "absent" / "chats.db"
        check(chat_store.list_conversations(missing) == [],
              "missing DB lists as empty instead of raising")
        try:
            with chat_store.connect(missing, create=False):
                pass
            check(False, "connect(create=False) on a missing DB should raise")
        except FileNotFoundError:
            check(True, "connect(create=False) on a missing DB raises FileNotFoundError")

        # ---- degrade: schema-less / corrupt DB must not hard-fail the UI -----
        # (PR #23 review issue 1: the sidebar list is the first store call
        # the app renders; a 0-byte or corrupt file must yield [], not raise.)
        schemaless = Path(tmp) / "schemaless.db"
        schemaless.write_bytes(b"")  # e.g. interrupted copy; sqlite creates
        # the empty file BEFORE init_db runs, so this state is reachable.
        check(chat_store.list_conversations(schemaless) == [],
              "schema-less 0-byte DB lists as empty instead of raising")
        corrupt = Path(tmp) / "corrupt.db"
        corrupt.write_text("this is not a database", encoding="utf-8")
        check(chat_store.list_conversations(corrupt) == [],
              "corrupt DB lists as empty instead of raising")
        try:
            chat_store.get_messages(1, corrupt)
            check(False, "get_messages on a corrupt DB should raise")
        except sqlite3.DatabaseError:
            check(True,
                  "get_messages on a corrupt DB raises sqlite3.DatabaseError "
                  "(a _STORE_ERRORS member; _load_conversation catches it)")

        # ---- corrupt payload row: JSONDecodeError is a ValueError, so the
        # _load_conversation guard (which catches ValueError) covers it.
        bad_payload = Path(tmp) / "badpayload.db"
        cid_bad = chat_store.create_conversation(bad_payload)
        with chat_store.connect(bad_payload) as conn:
            conn.execute(
                "INSERT INTO messages(conversation_id, role, content, "
                "payload_json) VALUES(?, 'assistant', 'x', '{not json')",
                (cid_bad,),
            )
        try:
            chat_store.get_messages(cid_bad, bad_payload)
            check(False, "corrupt payload_json should raise")
        except ValueError:
            check(True,
                  "corrupt payload_json raises ValueError (JSONDecodeError); "
                  "_load_conversation catches ValueError alongside _STORE_ERRORS")

    print("all test_chat_store checks passed")


if __name__ == "__main__":
    main()
