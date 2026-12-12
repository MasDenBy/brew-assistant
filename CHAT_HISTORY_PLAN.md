# CHAT_HISTORY_PLAN.md — Persisted chat history & conversation resume

Status: IMPLEMENTED (2026-12-12). Branch: `chat-history` (base `origin/main` @ 4fbb5dd).

## 1. Problem

`st.session_state.messages` is the only conversation store. Restarting the
Streamlit app, closing the browser tab, or pressing "Clear chat" loses the
whole dialogue. There is no way to list past conversations or continue one,
so multi-turn context (§6.3 dialogue history, import draft binding, style
disambiguation follow-ups) dies with the session.

## 2. Decisions (user-pinned 2026-12-12)

1. **Storage:** separate SQLite database `data/chats.db` (gitignored via the
   existing `data/` rule). Same patterns as `personal/db.py`: short-lived
   connections, WAL, `busy_timeout`, idempotent schema + version stamp.
   Deliberately NOT inside `brew.db`: "Clear personal data" must never delete
   chat history (separate file, separate concern).
2. **Resume scope:** messages (content + sources + scope + model + temperature
   + refused + personal panel data) AND the import draft binding
   (`import_draft_id`) — an old uncreated import draft becomes reachable
   again, closing the §6.8 resume gap. `tools_degraded`, `create_preview`,
   `discussed_recipe` stay session-only (see §6).
3. **UI:** sidebar list + "New chat" button + per-chat delete (with typed-ish
   confirmation). Titles auto-taken from the first user message. No rename
   control (out of scope §11).
4. **Save policy:** auto-save every turn (user message and assistant answer
   are appended immediately). No explicit save button.

## 3. Data model (`data/chats.db`)

```
meta(key TEXT PRIMARY KEY, value TEXT)             -- schema_version

conversations(
  id INTEGER PRIMARY KEY,
  created_at TEXT,
  updated_at TEXT,
  title TEXT,                                      -- NULL until first user msg
  draft_id INTEGER                                 -- import draft binding, NULL ok
)

messages(
  id INTEGER PRIMARY KEY,                          -- insertion order == chat order
  conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
  role TEXT NOT NULL,                              -- user | assistant
  content TEXT NOT NULL,
  payload_json TEXT                                -- assistant extras, NULL for user
)
```

- `payload_json` carries exactly the keys `_render_chat` reads beyond
  `role`/`content`: `sources`, `scope`, `model`, `temperature`, `refused`,
  `personal_records`, `personal_caption`. (`content` already embeds the
  deterministic prefix + applied-changes block, so rendering is complete.)
- Sources include chunk text (a few KB per answer). Accepted: local disk,
  and citations must still match the [N] markers after a resume.
- Deletes are hard (`DELETE` + optional VACUUM): deleting a chat means gone —
  no soft-delete machinery is needed for append-only local chat logs.
- New file, new `SCHEMA_VERSION = "1"`, no migrations yet.

## 4. New module: `chat_store.py` (repo root, alongside rag.py/ingest.py)

Mirrors `personal/db.py` in shape, but one behavioral difference: the chat DB
is created automatically on first use (`create=True` default). Chat history
is core UI, not an optional integration — unlike `brew.db`, whose "no
silent creation" rule exists to protect the Brewfather-disabled mode.

API (all offline, no network, no LLM):

```
connect(db_path=None, create=True)      # contextmanager, WAL, commit/rollback
init_db(conn)
create_conversation(db_path=None) -> int
append_message(conversation_id, msg)    # sets updated_at; auto-titles from the
                                        # first user message (truncated ~60 chars)
set_draft_binding(conversation_id, draft_id | None)
list_conversations(limit=50) -> rows    # id, title, updated_at (newest first)
get_messages(conversation_id) -> list[dict]   # role/content + payload extras merged
delete_conversation(conversation_id)
get_draft_binding(conversation_id) -> int | None
```

`get_messages` returns dicts shaped exactly like today's
`st.session_state.messages` entries so app.py needs no mapping layer.

Config: new key `chat_db: data/chats.db` in config.yaml; `config.py`
`load_config()` resolves it in the same path-resolution tuple as `user_db`.

## 5. App wiring (`app.py`)

- New session key `conversation_id` (None = fresh, unsaved chat). Conversations
  are created **lazily on the first user message**, so idle opens never
  pollute the list with empty chats.
- Write path: where `st.session_state.messages.append(...)` happens today
  (`_route_prompt` user append, `_deterministic_answer`, `_answer_question`),
  also call `chat_store.append_message`. The import-start turn additionally
  calls `set_draft_binding` when `import_draft_id` is set.
- Sidebar "Chats" section at the top of the sidebar (above Settings):
  - "➕ New chat" button: keeps the current conversation in the DB (it is
    already auto-saved), resets `conversation_id=None`, clears `messages`
    and the session keys listed in §6, rerun. Replaces the current
    "🗑️ Clear chat" button (clearing the view without deleting the stored
    chat).
  - List rows: title + humanized `updated_at`; click loads the conversation.
  - Per-row delete: two-step confirm (same pattern as
    `confirm_clear_personal`); deleting the *currently open* chat also
    resets to a fresh chat.
- Load path (pure function in chat_store + small glue in app.py):
  set `messages` from `get_messages`, restore `conversation_id`, and restore
  `import_draft_id` from the stored binding — `_session_draft()` already
  validates existence and pops the binding if the draft row is gone, so a
  dangling binding after "Clear personal data" degrades safely with no new
  code.

## 6. Session-key policy on resume

| Key | Persisted? | Why |
|---|---|---|
| `messages` | via chat_store | the point of the feature |
| `import_draft_id` (via `conversations.draft_id`) | yes | §6.8: drafts unreachable after restart "until the planned conversation-history feature"; binding restores edit/review/create flows |
| `conversation_id` | via the row itself | which chat is open |
| `create_preview` | no (popped on load) | transient confirm widget; §6.8 invalidation rules unchanged |
| `discussed_recipe` | no | bounded 2-followup memory (§6.6); stale across a restart |
| `tools_degraded` | no | per-app-session degradation only |
| `import_source` | no | set/popped, never read for logic |

## 7. Existing features that must not change

- `expand_query` / `history_turn_count` / prompt construction consume the
  restored `messages` exactly as they consume live ones — no prompt change,
  so the prompt byte-identity gates (§6.5/§6.6) are untouched.
- Model-switch warning caption works automatically off restored messages.
- Refusals keep sources hidden on resume (`msg["refused"]` persists).
- Retrieval itself is re-run per turn; nothing about ChromaDB changes.
- "Clear personal data" does not touch chats.db; a bound draft that was
  dropped dangles and is cleaned up lazily by `_session_draft`.

## 8. Edge cases

- chat_store failures (corrupt/unopenable/0-byte-schema-less db): degrade to
  the in-memory chat as today — `list_conversations` returns [], the sidebar
  call is double-guarded in app.py, and `_load_conversation` catches
  ValueError (covers json.JSONDecodeError from a corrupt payload row).
  Chat must never hard-fail because its history store is broken. WAL
  sidecars (`-wal`/`-shm`/`-journal`) are gitignored via `data/chats.db*`.
- The chat-input turn runs before the rerun in which the sidebar list
  refreshes; `updated_at`/titles simply catch up on the next rerun.
- Unbounded storage: local disk; delete is per-chat. No cap (MVP).
- Single local user; no multi-window/multi-process locking concerns beyond
  what WAL already covers.

## 9. Tests (offline, no network/LLM)

- `tests/test_chat_store.py`: create/append/list/get/delete; title auto-set
  from first user message; draft-binding roundtrip; payload round-trip keeps
  sources/scope/model/refused/personal fields intact; schema version stamped;
  parent dir created; get_messages dict shape equals app's message shape.
- `tests/test_chat_resume.py`: a scripted message list (incl. refusal row,
  personal-panel row, prefix+changes row) saved via the store and loaded back
  yields identical `st.session_state.messages` content and roles; loading
  pops `create_preview` and restores `import_draft_id` (glue extracted into a
  testable pure function, not buried in `main()`).
- `tests/test_write_invariant.py`: unchanged — chat_store writes only its own
  db; no new Brewfather write path; no model-initiated write.
- Existing suites must stay green with `data/chats.db` absent (lazy create)
  and present.

## 10. Manual verification (not offline-testable)

- Mid-dialogue app restart → resume → "Which yeasts are good for this
  style?" still resolves the anaphora (§6.3 behavior across restarts).
- Import draft: start import, restart, resume chat → "add it to Brewfather"
  still routes to the same draft; created drafts answer idempotently.
- Sources panels and [N] citations match after a resume.
- Delete of the open chat; New chat keeps the old chat in the list.

## 11. Out of scope

- Renaming chats, searching chats, exporting them, LLM-generated titles,
  cross-device sync, multi-user, pinned/favorite chats, clearing-all button.
- Any change to retrieval, prompts, or the tool loop.

## 12. Implementation order

1. config.yaml + config.py: `chat_db` path.
2. `chat_store.py`: schema + CRUD (+ tests).
3. app.py wiring: lazy conversation create, append on both answer paths,
   draft binding, load/restore, sidebar Chats section (New chat / list /
   delete), replace "Clear chat".
4. Resume tests + invariant checks; full standalone test loop.
5. README structure/data-policy line; AGENTS.md gains §6.10 documenting the
   decisions above once implemented.
