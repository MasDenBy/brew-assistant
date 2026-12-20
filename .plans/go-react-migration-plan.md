# Go + React Migration Plan

- **Status:** Proposed
- **Created:** 2026-12-20
- **Scope:** Rewrite Brew Assistant's Python/Streamlit application as a Go backend and React frontend
- **Embedding decision:** Ollama `embeddinggemma-2:270m`; fallback `qwen3-embedding:0.6b` (see [Embedding model and fallback](#embedding-model-and-fallback))

## Branch and PR policy

- `vnext` is the replacement default/integration branch for this migration.
- All new feature branches must be created from the latest `origin/vnext`.
- All migration PRs must target `vnext`, not `main`.
- `main` is treated as legacy/frozen while the migration is in progress.
- Repository setting follow-up: change GitHub's default branch for `MasDenBy/brew-assistant` from `main` to `vnext`. At plan creation, `origin/HEAD` still points to `origin/main`.

---

## Recommended approach: side-by-side rewrite in vertical slices

This is a rewrite rather than a code translation. Python has `rag.py` (about 1,100 lines), Streamlit, LangChain, ChromaDB, `sentence-transformers`, and an LLM tool loop. The Go/React version should preserve the *behaviour and data formats*, but use simpler, more explicit components.

Keep the Python app working and frozen as a reference implementation. Build the Go + React app alongside it, feature by feature, and switch over once parity is proven.

`BREW_BOT_PLAN.md` referenced by `AGENTS.md` is not in the repository, so the plan below is based on `AGENTS.md`, `README.md`, and the source.

---

## Target architecture

```text
React + TypeScript SPA (Vite)
        │ REST + SSE (same origin)
        ▼
Go server (net/http, single binary, localhost only)
  ├── Chat orchestration ──────► Ollama /api/chat (streaming, tools)
  ├── Retrieval ───────────────► Ollama /api/embed → exact cosine search
  ├── Ingest (port of ingest.py)
  ├── Brewfather client (sync, create-only)
  └── SQLite
        ├── data/chats.db       (existing schema)
        ├── data/user_data/brew.db (existing schema)
        └── data/knowledge.db   (replaces ChromaDB)
```

### Technology choices

| Concern | Choice | Why |
|---|---|---|
| Backend HTTP | Go standard library `net/http` + `ServeMux` | Enough for this API; best for learning Go |
| Streaming | Server-Sent Events | One-way token/status streaming fits chat; simpler than WebSockets |
| LLM | Direct Ollama HTTP API | Removes LangChain; streaming and tool calling are straightforward JSON |
| Embeddings | **Chosen:** `embeddinggemma-2:270m` via Ollama `/api/embed` | Strong English retrieval, 8K context, ~300–380 MB, one runtime dependency, no CGO/ONNX packaging |
| Vector store | SQLite tables + in-process exact cosine similarity | At about 1,700 chunks brute-force search is milliseconds; no vector database needed |
| Chat/personal DB | Existing SQLite files and schemas | Preserves user data; no migration project for chats or recipes |
| SQLite driver | Pure-Go driver such as `modernc.org/sqlite` | No C compiler on Windows; easier single-binary builds |
| Frontend | React + TypeScript + Vite | Standard learning stack |
| Data fetching | TanStack Query or a small typed fetch layer | Avoid global state unless needed |
| Markdown | React Markdown + `rehype-sanitize` | LLM and document text must not become raw HTML |
| Distribution | Go binary embedding the built SPA | One executable plus config, databases, and Ollama |

### Embedding model and fallback

**Chosen model:** `embeddinggemma-2:270m`, served by Ollama through `/api/embed`.

```powershell
ollama pull embeddinggemma-2:270m
```

```yaml
embedding_model: embeddinggemma-2:270m
```

Use the **`270m`** tag specifically, not `latest`. `latest` is the 1.3 GB multimodal 740m build; the text-only 270m variant is what this text-only brewing corpus needs.

| Property | Value |
|---|---|
| Model | `embeddinggemma-2:270m` (text-only) |
| Dimensions | 768 |
| Context | 8K tokens — covers the existing 2,600-character chunk cap without truncation |
| Download | ~300–380 MB |
| Vector storage | About 5 MB for 1,700 chunks at full 768 dimensions |
| Why chosen | Newer generation, strong English retrieval, small enough to sit beside the 7B chat model on the 12 GB RTX 3060 |

The current Python app uses `all-MiniLM-L6-v2` through `sentence-transformers`, which has a 256-token limit and likely truncates longer recipe/style chunks. Migrating is a chance to fix that, but it requires a **full re-ingest** — vectors from different models cannot be mixed.

Implementation requirements:

- Apply EmbeddingGemma 2's task prefixes in the Go embedding client, at ingest and at query time:
  - Query: `task: search result | query: <question>`
  - Document: `title: <chunk title> | text: <chunk content>`
  - Untitled document: `title: none | text: <chunk content>`
- Use the existing chunk `title` metadata when embedding documents. Do not rely on Ollama to add prefixes.
- Store the embedding model name, vector dimension (`768`), and a knowledge-store generation ID. Refuse to query or append if they do not match the configured model.
- Keep full 768 dimensions; do not truncate via Matryoshka, because storage is negligible at this corpus size.
- Add the model pull to setup and preflight checks.

#### Acceptance gate for the embedding swap

The gate dataset is `tests/eval_questions.csv` only:

- **Included:** all 27 rows whose `expected_keywords` is not `MANUAL` — rows 1–10, 12, and 14–29.
- **Excluded:** row 11 ("Is chocolate malt a good substitute for Cascade hops?") and row 13 ("What should I brew today?"), because both are marked `MANUAL`.
- **Not counted in the 27:** `eval_personal.csv`, `eval_intake.csv`, and `eval_import.csv` are integration-specific and do not exercise embeddings. `eval_conversations.csv` (3 multi-turn rows) is reported separately as a 3/3 regression check and does not change the denominator.
- Rows 27–29 currently have blank `pass_fail` fields in the CSV and must be run; the gate is not derived from committed `pass_fail` values.

Fixed run conditions: same corpus and chunking as baseline, `top_k: 8`, all search types, same chat model and prompt code, temperature `0`, and only the embedding model and generated vectors changed. Re-run the Python + `all-MiniLM-L6-v2` baseline first under these conditions.

**1. Retrieval gate — deterministic, LLM-free, primary**

Create `tests/retrieval_golden.json` containing, for each of the 27 rows, the question and hand-verified required source ID(s). Required documents come from reading the corpus, not from copying the old model's top-8 or top-1 result. Retrieval-scored subset **R = 25 rows**: the 27 rows minus rows 24 and 25 (off-topic questions with no expected brewing source; they remain in the end-to-end gate).

Pass requires all of:

- **Hit@8 = 25/25 (100%)** on R — every retrieval-scored row retrieves at least one required source in the top 8.
- **Required-document Recall@8 ≥ the Python/MiniLM baseline.**
- **Zero per-row losses:** no row that retrieved a required document at baseline may miss all its required documents after the swap.

**2. End-to-end gate**

Run the public eval with the new index and require:

- **27/27 PASS, 0 FAIL** across the non-MANUAL rows.
- **0 INVALID citations** in the citation audit.
- A failure may be treated as pre-existing only if the same row also FAILs on the MiniLM baseline under identical settings; otherwise the swap is blocked.

**3. Go/Python parity gate — different question from swap quality**

With both Python and Go indexing the same corpus using the chosen model, the ordered top-8 source IDs must match on **27/27 (100%)** of the rows (plus vector scores within `1e-4`). This proves the port. Exact order must **not** be required against the old MiniLM baseline: rankings are expected to change with the embedding model, and locking old order would reject legitimate retrieval improvements.

**Fallback 1 — `qwen3-embedding:0.6b`:** use if `embeddinggemma-2:270m` fails the retrieval acceptance gate.

```powershell
ollama pull qwen3-embedding:0.6b
```

- 639 MB, 1,024 dimensions, 32K context, strong multilingual retrieval.
- Needs its own query instruction prefix; re-ingest with a new knowledge-store generation and the new dimension.
- Heavier than EmbeddingGemma 2 but still practical on the RTX 3060.

**Fallback 2 — ONNX Runtime in Go with `all-MiniLM-L6-v2`:** use only if both Ollama models regress and closest parity with the current store is required. It keeps the current embedding model but adds an ONNX shared-library dependency and complicates Windows packaging.

**Fallback 3 — temporary Python embedding sidecar:** fastest parity path, but keeps two runtimes. Do not make the permanent design depend on it unless both Go-native options fail evaluation.

Do not start with `nomic-embed-text` or `bge-m3`: they are older, and bge-m3's sparse/hybrid advantages are not exposed through Ollama's simple embedding API.

---

## What maps to what

| Current Python | Go/React target |
|---|---|
| `app.py`, Streamlit UI | React SPA; stream rendering, chat list, settings, sources |
| `rag.py` + LangChain + Chroma | Go RAG package + Ollama client + SQLite knowledge store |
| `ingest.py` | `brew ingest` Go subcommand |
| `chat_store.py` | Go chat store using the same `chats.db` schema and `payload_json` shape |
| `personal/*` | Go packages; port in later phases, preserve `brew.db` schema |
| `agent/*` | Go agent loop using Ollama native tool calls |
| `integrations/brewfather/*` | Go HTTP client; preserve allowlist and create-only rules |
| `collectors/*` | **Leave in Python initially** |
| `tests/*`, `run_eval.py` | Port unit tests with each slice; adapt eval runner to call the Go API |

Collectors are offline data-preparation scripts. They already produce Markdown/CSV on disk, which is a clean boundary: Python collectors → `collected_data/` → Go ingest. Porting nine HTML scrapers adds little Go/React learning value and a lot of maintenance.

---

## API shape

Keep all business logic server-side. React should not compose prompts, decide refusals, or implement retrieval rules.

Suggested endpoints:

```text
GET    /api/bootstrap                  config, models, scopes, feature flags
POST   /api/chat                       optional conversation_id; returns SSE
GET    /api/chats                      conversation list
GET    /api/chats/{id}                 messages with stored metadata
DELETE /api/chats/{id}
POST   /api/ingest                     background re-ingest job
GET    /api/ingest/{jobId}             status

Personal features, later:
POST   /api/personal/sync
GET    /api/personal/status
DELETE /api/personal/data
GET    /api/drafts/{id}
POST   /api/drafts/{id}/create         confirmed Brewfather creation
```

### Chat streaming contract

`POST /api/chat` returns SSE events:

```text
start      { conversation_id, user_message_id, assistant_turn_id, replayed? }
sources    { revision, sources: [...] }  // repeatable; replaces previous panel
tool       { step, call_id, name, label, phase, ok?, duration_ms? }
change     { step, call_id, text }       // applied local-draft change
notice     { level, code, text }         // info/warning; stable machine code
delta      { text }
done       { conversation, message, draft_id?, session? }
error      { code, message, retryable }
```

Event semantics:

- `tool` is the dedicated event for tool activity. `phase` is `started` or `finished`; `name` is one of the allowlisted tool names; `label` is the server-provided human label. React renders it as an activity row with spinner/check/error, separate from the answer.
- `change` reports an applied local-draft change and is rendered as a distinct change row/card. The canonical list is returned in `done.message` and persisted as `applied_changes` so reload matches the live turn.
- `notice` replaces free-text `status` for agent/context warnings. Stable codes include `context_refreshed`, `tools_degraded`, `tools_unsupported`, and `steps_exhausted`. React maps `level`/`code` to icon and styling; `text` is the accessible fallback.
- `tools_degraded` is session state, not only a message: enforce it server-side for the session and include `session.tools_degraded` on `done` so React can restore the notice. Do not let the client alone decide whether tools may run next turn.
- Tool arguments, tool results, personal records, and error payloads never appear in progress events. Only allowlisted tool names, safe labels, and status metadata are streamed.
- `sources` revision starts at 1; after an `edit_draft` refresh emit revision 2 with the refreshed documents before the next generation. The latest revision replaces the panel.
- The loop may finish through reused `final_text` (no-tool-call response) with no `delta` events; React must handle `done` arriving with the complete message.
- Unknown event types/fields are ignored by the client for forward compatibility.

Important details:

- The server persists the user message immediately and the assistant message only when complete.
- The client sends a required `client_turn_id`; retrying the same turn must not create duplicate messages (see storage below).
- Only one active generation per conversation.
- Closing the connection cancels the Ollama request.
- Persisted messages keep the current metadata fields: `sources`, `scope`, `model`, `temperature`, `refused`, `personal_records`, `personal_caption`, plus `applied_changes`.
- Transient tool activity is not persisted by default; applied changes and final message metadata are, so a reloaded chat shows the same answer state it showed after completion.

#### Turn idempotency storage (`chat_turns`)

Do not put `client_turn_id` on `messages`: a turn is a unit with two messages plus in-flight state, and two rows cannot share a uniqueness constraint cleanly. Add one additive table to `chats.db`; leave `messages` and `conversations` unchanged.

```sql
CREATE TABLE IF NOT EXISTS chat_turns (
  client_turn_id       TEXT PRIMARY KEY,          -- opaque UUID from client, globally unique
  conversation_id      INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
  user_message_id      INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
  assistant_message_id INTEGER REFERENCES messages(id) ON DELETE SET NULL,
  request_hash         TEXT NOT NULL,             -- SHA-256 of canonical request inputs
  status               TEXT NOT NULL CHECK (status IN ('running', 'completed', 'failed', 'cancelled')),
  attempts             INTEGER NOT NULL DEFAULT 1,
  error_code           TEXT,
  created_at           TEXT NOT NULL,
  updated_at           TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_chat_turns_conversation
  ON chat_turns(conversation_id, created_at);

CREATE UNIQUE INDEX IF NOT EXISTS idx_chat_turns_one_running
  ON chat_turns(conversation_id) WHERE status = 'running';
```

Key decisions:

- **`client_turn_id` is required on `POST /api/chat` and globally unique, not scoped to a conversation.** The first turn can arrive without a `conversation_id` and create one lazily. If the stream drops before the client learns the conversation ID, a retry must still find the turn and the conversation it created.
- **`request_hash`** covers the canonical question and generation inputs (`model`, `temperature`, `top_k`, `scope`, and mode flags). Reusing a `client_turn_id` with a different question/body, or with a different explicit `conversation_id`, returns `409 idempotency_conflict`; never replay an answer for a different request.
- **State machine on `POST /api/chat`:**
  - no row: in one transaction create the conversation if needed, insert the user message, and insert `chat_turns(status='running')`;
  - `running`: return `409 turn_in_progress`; never start a second generation;
  - `completed`: emit `start {replayed: true}` and `done` with the stored assistant message; no LLM call, no deltas, no new rows;
  - `failed` / `cancelled`: if the hash matches, atomically reclaim the row as `running`, increment `attempts`, reuse the existing user message, and generate; do not insert the user message again.
- Completion inserts the assistant message, sets `assistant_message_id`, and sets `status='completed'` in one transaction. Failure/cancellation stores no partial assistant message. A second `POST` with a **new** `client_turn_id` while the conversation has a running turn gets `409 conversation_busy`.
- At server startup, mark stale `running` rows `failed` with `error_code='interrupted'`; there is one local server process, so no distributed lease is needed.
- `client_turn_id` is generated fresh per user turn (UUID v4/v7), not per message or per conversation. Missing/empty/overlong IDs return `400`.
- Deleting a conversation cascades to both `messages` and `chat_turns`.

Compatibility with the existing `chats.db`:

- The migration is additive (`CREATE TABLE/INDEX IF NOT EXISTS`); Python's `chat_store.py` reads and writes the same `conversations` and `messages` tables unchanged and ignores `chat_turns`.
- Do not use the existing `meta.schema_version` key for the Go migration; Python's `init_db` overwrites it with `"1"`. Use `PRAGMA user_version` or a separate `go_schema_version` key, and keep the migration idempotent.
- Existing messages have no turn rows and need no backfill; they load as before. Replaying is available only for turns created through the new API.
- A rollback to Python after Go writes messages is safe: messages remain ordinary rows; the unused `chat_turns` table does not affect Python.

Tool side effects are outside this transaction boundary: tool calls are read-only except validated local `edit_draft`. A completed turn is never regenerated, so its edits cannot be duplicated. If a failed/cancelled turn is retried after a draft edit already applied, it regenerates against the current draft; `draft_ops.is_noop` still prevents reapplying the same value. Remote Brewfather creation remains a separate confirmed endpoint, not part of a chat turn.

The React app keeps a small state machine: streaming state, optimistic user bubble, tool/notice activity list, replace with the canonical persisted message on `done`.

---

## Migration phases

### M0 — Baseline and contracts

**Size: small**

- Record the current test and live-eval baseline on a copy of the data.
- Capture representative `chats.db` and `brew.db` copies as migration fixtures.
- Write down the SSE contract, DB compatibility rules, and the embedding-model metadata contract (`embeddinggemma-2:270m`, 768 dimensions, generation ID).
- Pull `embeddinggemma-2:270m` and run the retrieval acceptance gate on the real corpus before M1 depends on it.
- Establish the rule: Python remains the behavioural oracle until cutover.
- Create all migration branches from `origin/vnext` and open PRs against `vnext`.

**Exit gate:** baseline documented; sample databases and eval fixtures saved; `embeddinggemma-2:270m` passes the [acceptance gate](#acceptance-gate-for-the-embedding-swap) (27/27 end-to-end, 25/25 hit@8, no retrieval losses vs baseline), with a `qwen3-embedding:0.6b` bake-off if the gate fails.

### M1 — Go + React walking skeleton

**Size: medium–large**

- Create `server/` Go module and React app.
- Port config loading so `config.yaml` remains the model/configuration source of truth.
- Implement config/model listing, SQLite chat CRUD, Ollama streaming, and SSE.
- Implement a first retrieval slice:
  - port chunking and loading rules from `ingest.py`;
  - embed chunks through Ollama with `embeddinggemma-2:270m` and the required query/document prefixes;
  - store chunks, vectors, model metadata, and dimension in `knowledge.db`;
  - exact cosine search with type filtering and a metadata compatibility check.
- Build the React chat shell: history, streaming Markdown, sources, new chat, delete, resume.
- Build the SPA into the Go binary for production.

**Exit gate:** a public brewing question streams a cited answer in the browser; refreshing the page still shows the conversation; restarting the server preserves it.

### M2 — Public RAG parity

**Size: large**

Port the hard-won deterministic logic:

- query expansion using previous user turns;
- short follow-up handling;
- part-number pinning;
- style-title pinning and tightest-style matching;
- multi-guideline disambiguation;
- history token budgeting;
- two-tier factual/advice prompt and refusal phrase;
- citation normalization and refusal source hiding;
- never-render-empty fallback;
- re-ingest with generation-based atomic replacement instead of stale Chroma handles.

Add the remaining UI controls: model choice, temperature, Top-K, search scope, source toggle, model provenance and switch notice, re-ingest status.

**Exit gate:** Python and Go retrieve the same expected documents for the golden cases; public eval rows pass 27/27 with `embeddinggemma-2:270m` (or the accepted fallback `qwen3-embedding:0.6b`); 25/25 retrieval hit@8, 0 INVALID citations, and deterministic replies, citation normalization, and prompt fixtures match.

### M3 — Personal-data read path

**Size: large, optional**

- Port SQLite repository and Brewfather sync to a Go CLI/API job.
- Port matching, stock coverage, prefetch classification, rendered `<user_data>` context, and personal prompt gating.
- Port capability probing and the bounded tool loop for read-only tools.
- React sidebar: sync status, sync action, personal-data panel, clear data.

**Exit gate:** with the integration disabled, prompts are unchanged; read-only tools cannot mutate anything; missing tracked data never renders as zero.

### M4 — Recipe import and Brewfather creation

**Size: large, optional**

- Port extraction, JSON repair retry, validation, unit conversion, planning.
- Preserve `recipe_drafts` and `ops_log`.
- Port `edit_draft`, post-edit context refresh, and import style pinning.
- Port create preview: validate the reviewed payload against the current draft, set the pending claim, make exactly one `POST /v2/recipes`, store hash-only audit.
- Build the React review card, preview, checkbox, and confirmation state.

**Exit gate:** the existing write invariants hold:

- no PATCH/PUT/DELETE path exists;
- the model cannot trigger remote creation;
- preview payload must equal the confirmed payload;
- retries and double-clicks cannot create twice.

### M5 — Cutover and cleanup

**Size: medium**

- Run Python and Go against copies of real data and compare eval results.
- Package the Go binary with embedded frontend.
- Update README/launch instructions and database backup guidance.
- Switch the default launcher.
- Keep the Python app archived until several real sessions pass, then remove it.
- Decide whether collectors and the eval runner stay Python.
- Merge the completed migration into `vnext`; only after the cutover is accepted should `vnext` be promoted or made the repository default in place of `main`.

**M3 and M4 can be deferred indefinitely** if the goal is a public brewing assistant. Do not let Brewfather/import complexity block replacing the core.

---

## Correctness strategy

The biggest risk is silent behaviour drift. Guard against it with:

1. **Golden retrieval fixtures** — question, scope, expected ordered source IDs comparing Python and Go.
2. **Prompt fixtures** — assert message lists are byte-identical for the same inputs, especially the "no personal data" path.
3. **Ported unit tests** — start with citation rules, units, query expansion, style matching, draft operations, and stock checks.
4. **Fake Ollama server** — `httptest` server emitting deterministic streaming chunks and tool calls.
5. **Live eval** — run existing questions against the Go server and compare keyword/citation/refusal outcomes.
6. **DB round-trip tests** — open copies of the existing SQLite files and assert titles, bindings, payload metadata, and reply rendering survive.

Do not gate on token-for-token identical LLM output; gate on retrieval, prompt inputs, deterministic transformations, invariants, and eval outcomes.

---

## Security and local-first constraints to preserve

- Bind to `127.0.0.1` by default.
- No cloud APIs, telemetry, or remote assets required at runtime.
- Keep credentials in environment variables; never expose secrets through `/api/bootstrap`.
- Reject cross-origin state-changing requests; use same-origin serving and, in development, a Vite proxy.
- Sanitize Markdown from documents and model output.
- Preserve the Brewfather allowlist, read scopes, explicit confirmation, and create-only rule.
- Keep `chats.db` separate from `brew.db`, so clearing personal data cannot delete chats.
- Do not let Go and Python write the same live DB simultaneously; use copies during migration.

---

## Main risks

| Risk | Mitigation |
|---|---|
| New embedding model lowers retrieval quality | Run the M0 acceptance gate on the real corpus; fall back to `qwen3-embedding:0.6b`, then ONNX MiniLM or a temporary sidecar only if both Ollama models fail |
| Tool-calling differences after dropping LangChain | Use Ollama's native tools API; test with every configured model |
| Scope explosion from personal/Brewfather/import | Deliver public RAG first; make M3/M4 separate milestones |
| Stream disconnects create duplicates or lost messages | Server-owned turns, `client_turn_id`, persist on completion |
| Re-ingest while chatting serves stale data | Write a new knowledge generation, atomically activate it, let in-flight turns keep their snapshot |
| Windows packaging complexity | Pure-Go SQLite and pure-Go binary first; avoid ONNX/CGO unless required |

---

## Suggested first step

Start with **M0 plus a narrow M1**: one hard-coded public question path through Go → Ollama → SSE → React, then add SQLite chat history and ingestion. That proves the architecture early without first porting Brewfather, collectors, or the agent loop.

The embedding path is settled: **`embeddinggemma-2:270m` through Ollama**, with a quick retrieval acceptance check in M0. If it regresses against the Python baseline, evaluate **`qwen3-embedding:0.6b`** before considering ONNX MiniLM or a Python sidecar.
