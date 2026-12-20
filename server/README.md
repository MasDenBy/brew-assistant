# Brew Assistant — Go server + React SPA (M0/M1)

The Go + React rewrite lives beside the frozen Python/Streamlit reference
implementation. Behaviour stays in the Go server; the React app only renders
state and streams SSE events.

## Layout

```text
server/
├── cmd/brew/main.go        # `brew [serve]`, `brew ingest`, `brew retrieval-eval`
├── internal/config/        # config.yaml loader (paths, model settings, knowledge settings)
├── internal/chats/         # chats.db store: conversations, messages, additive chat_turns
├── internal/knowledge/     # document loading/chunking, knowledge.db store, exact cosine search
├── internal/ollama/        # /api/chat streaming, /api/embed, /api/tags
├── internal/rag/           # prompt, public-path messages, citations, retrieval engine
├── internal/api/           # REST + SSE handlers, ingest jobs, static SPA serving
└── internal/webui/         # //go:embed of dist/ (built React app)
web/                        # Vite + React + TypeScript SPA (source)
```

## Requirements

- Go 1.27+ (pure-Go SQLite driver, no C compiler needed)
- Node.js + npm (only to build the SPA)
- Ollama at `http://localhost:11434` with the configured chat model and
  `ollama pull qwen3-embedding:0.6b` (the M0-accepted fallback; see
  `tests/baselines/`)

## Quick start

```powershell
# 1. Build the SPA into server/internal/webui/dist and build the binary
.\server\build.ps1

# 2. Embed the collected_data corpus into data/knowledge.db
.\server\bin\brew.exe ingest

# 3. Start the local server (http://127.0.0.1:8080)
.\server\bin\brew.exe serve
```

For frontend development, run the Go server on `:8080` and Vite separately:

```powershell
cd web
npm install
npm run dev          # proxies /api to http://127.0.0.1:8080
```

`brew` takes `-config <path>` on both subcommands; the default is
`config.yaml` in the working directory. `serve` also accepts `-addr`.

## Configuration added to `config.yaml`

The Python reference app still uses `chroma_dir` and `embedding_model:
all-MiniLM-L6-v2`. The Go server reads its own side-by-side keys:

```yaml
knowledge_db: data/knowledge.db
knowledge:
  embedding_model: qwen3-embedding:0.6b
  embedding_dimensions: 1024
  generation_id: "2"
  batch_size: 16
  query_template: "Instruct: Given a brewing question, retrieve relevant brewing documents that answer the question\nQuery: {text}"
  document_template: "{text}"
server:
  addr: 127.0.0.1:8080
ollama_url: http://localhost:11434
```

The M0 retrieval gate rejected `embeddinggemma-2:270m` (22/25 Hit@8, one
per-row loss) and accepted the planned fallback `qwen3-embedding:0.6b`
(25/25 Hit@8, Go/Python parity 27/27). Model-specific templates live in
`config.yaml` so switching embedding families is configuration plus re-ingest,
not a code change.

All model/generation settings (`model`, `models`, `temperature`, `top_k`,
`num_ctx`, `reasoning`, `max_history_turns`, `response_token_ratio`,
`data_dirs`, `chat_db`) are still read from the root of `config.yaml`.

## Implemented API

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/health` | liveness |
| GET | `/api/bootstrap` | models + settings, scopes, knowledge status, feature flags |
| POST | `/api/chat` | SSE chat turn (idempotent via required `client_turn_id`) |
| GET | `/api/chats` | conversation list (`{conversations: [...]}`) |
| GET | `/api/chats/{id}` | `{conversation, messages}` with stored metadata |
| DELETE | `/api/chats/{id}` | hard delete (cascades messages + turns) |
| POST | `/api/ingest` | start background re-ingest (`202`; `409` if running) |
| GET | `/api/ingest/{jobId}` | job status/progress/stats |

Cross-origin state-changing requests are rejected (`403
cross_origin_forbidden`); there is no CORS header. Unknown `/api/*` paths
return JSON 404, and other paths serve the embedded SPA with `index.html`
fallback.

### SSE chat contract

`POST /api/chat` validates the request (`client_turn_id`, question, explicit
`conversation_id`) before upgrading to `text/event-stream`. Events:

- `start` `{conversation_id, user_message_id, assistant_turn_id, replayed}`
- `sources` `{revision, sources: [{source, type, title, guideline, content}]}`
  — revision 1; the latest revision replaces the panel
- `tool` `{step, call_id, name, label, phase, ok?, duration_ms?}` — reserved
  for M3; accepted/rendered by the client
- `change` `{step, call_id, text}` — applied local-draft change (M4)
- `notice` `{level, code, text}` — stable machine code
- `delta` `{text}` — streamed raw model tokens
- `done` `{conversation, message, draft_id, session}` — canonical persisted
  assistant message (citations normalized, empty-output fallback applied)
- `error` `{code, message, retryable}`

The server persists the user message immediately and the assistant message
only when complete; failure/cancellation stores no partial assistant message.
Raw tokens stream as `delta`, while `done.message` is the canonical
finalized answer (the client replaces its streaming bubble with it). Closing
the connection cancels the Ollama request and marks the turn `cancelled`.

#### Turn idempotency (`chat_turns`)

`client_turn_id` is required (1–128 chars, no whitespace, globally unique).
`request_hash` is SHA-256 over canonical question/model/temperature/top_k/
sorted scope/mode. State machine:

- no row: in one transaction lazily create the conversation if needed, insert
  the user message and a `running` turn;
- `running`: `409 turn_in_progress`;
- `completed`: `start {replayed: true}` + `done` with the stored assistant
  message; no LLM call and no new rows;
- `failed`/`cancelled` with matching hash: reclaim as `running`, increment
  `attempts`, reuse the existing user message;
- new `client_turn_id` while the conversation has a running turn:
  `409 conversation_busy`;
- conflicting hash or a different explicit `conversation_id` for a reused
  `client_turn_id`: `409 idempotency_conflict`;
- server startup marks stale `running` rows `failed` with
  `error_code='interrupted'`.

### Database compatibility rules

- `chats.db`: `conversations` and `messages` keep the Python schema and
  `payload_json` shape (`sources`, `scope`, `model`, `temperature`,
  `refused`, `personal_records`, `personal_caption`, plus `applied_changes`).
  Go only adds the `chat_turns` table and its indexes with
  `CREATE ... IF NOT EXISTS`; Python's `meta.schema_version` stays untouched
  (Go stamps `PRAGMA user_version = 1`). Existing messages load unchanged;
  deleting a conversation cascades to `messages` and `chat_turns`.
- `knowledge.db` is a new file; Python's Chroma store is untouched.
- `brew.db` is not opened by the Go server in M1.

### Embedding metadata contract

- Model: `qwen3-embedding:0.6b` via Ollama `/api/embed`, 1024 dimensions
  (`generation_id: "2"`); `embeddinggemma-2:270m` (768 dims, generation "1")
  was evaluated and rejected by the M0 retrieval gate.
- Input templates are configuration (`knowledge.query_template` /
  `knowledge.document_template`, placeholders `{text}` / `{title}`):
  - Qwen3 query: `Instruct: Given a brewing question, retrieve relevant
    brewing documents that answer the question\nQuery: <question>`
  - Qwen3 document: raw chunk content (`{text}`)
  - EmbeddingGemma templates for reference: `task: search result | query:
    {text}` / `title: {title} | text: {text}` (untitled = `none`).
- Each build stores `embedding_model`, `dimensions`, `generation_id` and its
  vectors/chunks in `knowledge.db`; activation is atomic and old builds are
  removed in the same transaction. Retrieval refuses with
  `knowledge_not_ingested` / `knowledge_metadata_mismatch` when the active
  build is missing or does not match the configured metadata.
- Vectors are stored as float32 little-endian blobs; search is exact cosine
  similarity over an in-process snapshot with optional type filtering.
- Offline retrieval gate command:
  `brew retrieval-eval -golden tests/retrieval_golden.json -out report.json`.

## M0/M1 baseline notes (2026-12-20)

- `embeddinggemma-2:270m` pulled; `/api/embed` returns 768 dimensions.
- Python reference offline tests re-run green: `test_chat_store.py`,
  `test_citations.py`, `test_history_budget.py`, `test_refusal.py`,
  `smoke_ingest.py`.
- Fixture ingestion parity: 33 docs / 33 chunks match the Python golden
  (`server/internal/knowledge/testdata/python_fixtures_golden.json`).
- Real corpus: 1,774 docs → 1,811 chunks (35 split docs, 75 capped at 2,600
  chars, longest 2,592) — identical counts to Python `ingest.py`.
- Public prompt/message byte parity verified against Python golden fixtures
  (`server/internal/rag/testdata/`).
- Live smoke: a public brewing question streams a cited answer through
  `/api/chat`, the React SPA renders it with a numbered sources panel, and
  the conversation is restorable after refresh and server restart.
- M0 golden set `tests/retrieval_golden.json` (27 non-MANUAL rows) created
  and hand-verified against the corpus; `tests/retrieval_gate.py` and
  `brew retrieval-eval` evaluate MiniLM/EmbeddingGemma/Qwen3 reports.
- M0 retrieval gate: MiniLM baseline Hit@8 17/25 (recall 0.4946);
  `embeddinggemma-2:270m` failed at 22/25 with a row-8 per-row loss;
  planned fallback `qwen3-embedding:0.6b` passed at 25/25 (recall 0.8548)
  and Go/Python parity matched 27/27 (max score diff 2.89e-15).
- M0 end-to-end gate (fixed conditions, temperature 0): MiniLM baseline
  23/27 PASS (conversations 1/3); Qwen3 candidate 27/27 PASS, 0 FAIL, 0
  INVALID citations, conversations 3/3. Full evidence and baseline details
  are in `tests/baselines/M0_BASELINE.md`.

## Tests

```powershell
cd server
go test ./...
```

Offline tests cover config, document loading/chunking parity, knowledge store
+ cosine search + metadata mismatch refusal, Ollama client (fake HTTP
server), citation/refusal/history logic, chat store + legacy Python DB
compatibility + turn idempotency, and end-to-end API/SSE flows with a fake
Ollama server (streaming, replay, busy/cancel/reclaim, failure retry,
refusal/empty fallback, ingest job, static SPA, cross-origin rejection).

M0 retrieval / end-to-end gate harness (Python reference oracle):

```powershell
# Baseline Chroma + MiniLM top-8 report
.venv\Scripts\python.exe tests\retrieval_gate.py minilm --out baseline.json
# Go embedding report (qwen3 knowledge store)
.\server\bin\brew.exe retrieval-eval -out go.json
# Independent Python Ollama-embedding report (parity gate)
.venv\Scripts\python.exe tests\retrieval_gate.py ollama --out python.json
# Retrieval + Go/Python parity gate
.venv\Scripts\python.exe tests\retrieval_gate.py gate ^
  --baseline baseline.json --candidate go.json --python python.json
# End-to-end fixed-condition 27-row + 3-conversation gate (temperature 0)
.venv\Scripts\python.exe tests\m0_eval_gate.py --backend ollama --out eval_qwen3.json
```

Committed baseline/gate evidence lives in `tests/baselines/`; migration DB
fixtures are `server/internal/chats/testdata/legacy_chats.db` and
`tests/fixtures/db/brew_schema_v3_fixture.db` (synthetic, no personal data).
