"""SQLite store for chat history (past conversations, resume, draft binding).

Design (CHAT_HISTORY_PLAN.md):
- a SEPARATE file (`data/chats.db`, gitignored): "Clear personal data" must
  never delete chat history — separate file, separate concern;
- same patterns as personal/db.py: one short-lived connection per operation,
  WAL, busy_timeout, idempotent schema + version stamp;
- unlike the personal DB, the chat DB is created automatically on first use:
  chat history is core UI, not an opt-in integration, so the app never has
  to refuse or degrade just because the file does not exist yet;
- conversations are created lazily on the first user message, so idle app
  opens never pollute the sidebar list with empty chats;
- hard deletes: deleting a conversation means gone (append-only local chat
  log needs no soft-delete machinery).

Assistant messages carry the UI extras (sources, model, refusal flag,
personal panel data) as JSON in `payload_json`; `get_messages` merges them
back so the returned dicts have exactly the shape app.py appends to
`st.session_state.messages` — no mapping layer in the UI.
"""
from __future__ import annotations

import contextlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from config import load_config

SCHEMA_VERSION = "1"

# Resolved by config.py like every other path in config.yaml.
DEFAULT_DB = "data/chats.db"

MAX_TITLE_CHARS = 60

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(
  key TEXT PRIMARY KEY,
  value TEXT
);

CREATE TABLE IF NOT EXISTS conversations(
  id INTEGER PRIMARY KEY,
  created_at TEXT,
  updated_at TEXT,
  title TEXT,                                     -- NULL until first user msg
  draft_id INTEGER                                -- import draft binding, NULL ok
);

CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY,
  conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
  role TEXT NOT NULL,                             -- user | assistant
  content TEXT NOT NULL,
  payload_json TEXT                               -- assistant extras, NULL for user
);

CREATE INDEX IF NOT EXISTS idx_messages_conversation
  ON messages(conversation_id, id);
"""


def resolve_db_path(db_path: str | Path | None = None) -> Path:
    """Explicit argument wins; otherwise the config-resolved `chat_db` path."""
    if db_path is not None:
        return Path(db_path)
    return Path(load_config().get("chat_db", DEFAULT_DB))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@contextlib.contextmanager
def connect(db_path: str | Path | None = None, create: bool = True):
    """Open a short-lived connection; commit on success, rollback on error.

    `create=True` (the default) also makes the parent directory. Callers that
    want a missing file to surface instead of creating one pass create=False.
    """
    path = resolve_db_path(db_path)
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    elif not path.exists():
        raise FileNotFoundError(f"chat DB not found: {path}")
    conn = sqlite3.connect(path, timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(conn: sqlite3.Connection) -> None:
    """Create the schema idempotently and stamp its current version."""
    conn.executescript(_SCHEMA)
    conn.execute(
        "INSERT INTO meta(key, value) VALUES('schema_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (SCHEMA_VERSION,),
    )


def init_db_file(db_path: str | Path | None = None) -> Path:
    """Convenience for setup paths: create the DB file and return its path."""
    path = resolve_db_path(db_path)
    with connect(path) as conn:
        init_db(conn)
    return path


# ---------------------------------------------------------------- conversations

def create_conversation(db_path: str | Path | None = None) -> int:
    """Insert an untitled conversation row; returns its id."""
    with connect(db_path) as conn:
        init_db(conn)
        cur = conn.execute(
            "INSERT INTO conversations(created_at, updated_at, title, draft_id) "
            "VALUES(?, ?, NULL, NULL)",
            (_now(), _now()),
        )
        return int(cur.lastrowid)


def append_message(conversation_id: int, msg: dict, db_path=None) -> None:
    """Append one chat message and bump the conversation's updated_at.

    `msg` is a `st.session_state.messages` entry: `role` + `content`, plus the
    assistant extras (sources, scope, model, temperature, refused,
    personal_records, personal_caption) which are stored as payload_json.
    The title is auto-set from the FIRST user message (plan §4: no LLM).
    """
    role = msg.get("role") or "user"
    content = msg.get("content") or ""
    extras = {
        key: value for key, value in msg.items()
        if key not in ("role", "content")
    }
    payload_json = json.dumps(extras, ensure_ascii=False) if extras else None
    with connect(db_path) as conn:
        init_db(conn)
        conn.execute(
            "INSERT INTO messages(conversation_id, role, content, payload_json) "
            "VALUES(?, ?, ?, ?)",
            (conversation_id, role, content, payload_json),
        )
        conn.execute(
            "UPDATE conversations SET updated_at = ? WHERE id = ?",
            (_now(), conversation_id),
        )
        if role == "user":
            conn.execute(
                "UPDATE conversations SET title = ? "
                "WHERE id = ? AND title IS NULL",
                (_title_from(content), conversation_id),
            )


def _title_from(content: str) -> str:
    text = " ".join((content or "").split())
    if len(text) > MAX_TITLE_CHARS:
        text = text[: MAX_TITLE_CHARS - 1].rstrip() + "…"
    return text or "Untitled chat"


def set_draft_binding(
    conversation_id: int, draft_id: int | None, db_path=None
) -> None:
    """Bind (or clear) the conversation's local import draft."""
    with connect(db_path) as conn:
        init_db(conn)
        conn.execute(
            "UPDATE conversations SET draft_id = ? WHERE id = ?",
            (draft_id, conversation_id),
        )


def get_draft_binding(conversation_id: int, db_path=None) -> int | None:
    with connect(db_path) as conn:
        row = conn.execute(
            "SELECT draft_id FROM conversations WHERE id = ?",
            (conversation_id,),
        ).fetchone()
    return int(row["draft_id"]) if row and row["draft_id"] is not None else None


def list_conversations(db_path=None, limit: int = 50) -> list[dict]:
    """Recent conversations, newest first (id, title, updated_at, draft_id).

    Degrades to [] on ANY store failure — missing file, schema-less 0-byte
    file (a window `connect(create=True)` itself has before init_db), or a
    corrupt "not a database" file. The sidebar is the first thing the app
    renders, so it must never hard-fail (plan §8); the open chat keeps
    working via the guarded write/load paths.
    """
    try:
        with connect(db_path, create=False) as conn:
            rows = conn.execute(
                "SELECT id, title, updated_at, draft_id FROM conversations "
                "ORDER BY updated_at DESC, id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
    except (sqlite3.Error, OSError):
        return []
    return [
        {
            "id": row["id"],
            "title": row["title"] or "Untitled chat",
            "updated_at": row["updated_at"],
            "draft_id": row["draft_id"],
        }
        for row in rows
    ]


def get_messages(conversation_id: int, db_path=None) -> list[dict]:
    """All messages of one conversation, in chat order, UI-ready.

    The returned dicts match the entries app.py appends to
    `st.session_state.messages`: role + content plus the stored assistant
    extras (payload_json merged back in).
    """
    with connect(db_path) as conn:
        init_db(conn)
        rows = conn.execute(
            "SELECT role, content, payload_json FROM messages "
            "WHERE conversation_id = ? ORDER BY id",
            (conversation_id,),
        ).fetchall()
    messages = []
    for row in rows:
        msg = {"role": row["role"], "content": row["content"]}
        if row["payload_json"]:
            msg.update(json.loads(row["payload_json"]))
        messages.append(msg)
    return messages


def delete_conversation(conversation_id: int, db_path=None) -> None:
    """Hard delete: messages cascade, nothing is kept (plan §3)."""
    with connect(db_path) as conn:
        init_db(conn)
        conn.execute(
            "DELETE FROM conversations WHERE id = ?", (conversation_id,)
        )
