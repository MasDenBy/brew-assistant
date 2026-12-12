# 🍺 Brew Assistant

A **local-first chat application** for home brewers: ask about beer styles, hop/malt/yeast
substitutions, BJCP guidelines, or recipes, and get answers **grounded in a local document
library with inline source citations**.

Retrieval runs on ChromaDB + `sentence-transformers`; generation runs on a local LLM served by
[Ollama](https://ollama.com). No cloud APIs, no telemetry — documents and models stay on your
machine.

> Conventions and decisions: [`AGENTS.md`](AGENTS.md).

---

## Features

- 💬 Streamlit chat with streaming answers
- 📚 RAG over styles, BJCP guidelines, hops, malts, yeasts, recipes, and reference tables
- 🔎 **Search scope** filter by document type (sidebar multiselect)
- 🤖 **Model selector** in the sidebar — a curated candidate list from `config.yaml`
  (`models:`), or every model pulled into Ollama; labels unpulled candidates
- 📝 **Inline citations** in answers (`[1]`, `[2]` — numbered like the context blocks) plus a collapsible sources panel with matching numbers
- 🏷️ Per-answer **model provenance** (`model · T=…`) and a notice when switching models mid-chat
- ⚙️ Temperature and Top-K controls, re-ingest button; per-model overrides (`temperature`, `num_ctx`)
- ✅ 29-question evaluation suite with keyword scoring and a citation audit
- 🍺 **Personal brewer data** (optional Brewfather sync): inventory-aware answers, stock
  coverage checks, pasted-recipe intake with a review flow, and create-only write-back
  (details below)

---

## Requirements

| Requirement | Notes |
|---|---|
| **Python 3.11+** | Tested with 3.13 |
| **Ollama** | Running locally at `http://localhost:11434` |
| **Disk** | ~4–5 GB for a 7B quantized model; ~90 MB for the embedding model |
| **GPU** | Optional. NVIDIA RTX 3060 (12 GB) tested; a 7B quantized model runs fully on GPU |
| **OS** | Windows tested; macOS/Linux should work (only the venv activation command differs) |

The pinned `torch` build is **CPU-only** (`torch==2.15.0+cpu`), so embeddings run on CPU — that is
intentional. The LLM runs on the GPU via Ollama.

---

## Quick start

```powershell
# 1. Create and activate a virtual environment
python -m venv .venv
.venv\Scripts\Activate.ps1          # macOS/Linux: source .venv/bin/activate

# 2. Install dependencies (fully pinned)
pip install -r requirements.txt

# 3. Pull a chat model (the app defaults to qwen2.5:7b)
ollama pull qwen2.5:7b

# 4. Download the bulk data (test fixtures are NOT ingested into production)
python -m collectors

# 5. Build the vector store
python ingest.py

# 6. Start the chat UI
streamlit run app.py
```

Note: production ingest reads `collected_data/` only — the small self-authored fixtures
under `tests/data/` are used by tests exclusively (`tests/smoke_ingest.py`). That is why
running the collectors (step 4) is part of the setup before the app is usable.

If PowerShell blocks the activation script:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
```

---

## How it works

```
Question
   │
   ▼
ChromaDB similarity search (top_k chunks, optional type filter)
   │  embeddings: all-MiniLM-L6-v2 (CPU)
   ▼
Prompt: system rules + chat history + retrieved context blocks
   │
   ▼
Ollama chat model (streaming)
   │
   ▼
Answer with [N] citations + numbered retrieved-sources panel
```

Documents are chunked **by entity** (one hop/malt/yeast/style per chunk, one recipe per chunk,
one table row per chunk). Recipes, BJCP styles, and table rows are never split; an oversized
one of those entities is capped at 2,600 characters with an explicit truncation marker.

---

## Configuration

All settings live in [`config.yaml`](config.yaml). Relative paths resolve against the project
root; absolute paths (e.g. a UNC share) are used as-is.

| Key | Default | Purpose |
|---|---|---|
| `model` | `qwen2.5:7b` | Ollama model name. **The only place the model is configured.** |
| `models` | absent | Chat candidates for the sidebar dropdown: a map of model name → optional per-model overrides (`temperature`, `num_ctx`). Row order = dropdown order. Absent → dropdown lists every pulled model. |
| `temperature` | `0.3` | Generation temperature (sidebar slider overrides per session) |
| `top_k` | `8` | Chunks retrieved per question (sidebar slider overrides per session) |
| `num_ctx` | `16384` | Ollama context window — fits `top_k` chunks plus chat history |
| `data_dir` | `tests/data` | Legacy single directory (test fixtures only); ingest uses `data_dirs` |
| `data_dirs` | `[collected_data]` | Directories ingest reads from; missing ones are skipped with a warning |
| `collect_dest` | `collected_data` | Where collectors write (`<collect_dest>/<collector_id>/`) |
| `collectors` | `[diydog, bjcp, ba, whitelabs, wyeast, omega, fermentis, brewingtools, hop_substitutions]` | Collectors run by `python -m collectors` |
| `chroma_dir` | `data/chroma_db` | Persisted vector store (gitignored) |
| `embedding_model` | `all-MiniLM-L6-v2` | sentence-transformers embedding model |
| `user_db` | `data/user_data/brew.db` | Personal-data SQLite (gitignored; Brewfather sync cache, drafts, audit) |
| `chat_db` | `data/chats.db` | Chat-history SQLite (gitignored; past conversations, resume, draft binding) |
| `integrations.brewfather.*` | explicit `enabled: true/false` | Optional Brewfather sync: enabled/base_url/env-var names/resources/`allow_writes`/sync TTLs — see the Brewfather section below; the checked config is authoritative |
| `agent.*` | `tools: auto`, `max_tool_steps: 3`, `personal_context_max_chars: 4500`, `personal_top_k_cut: 4`, `import_context_max_chars: 6000` | Personal/import context budgets and the bounded tool loop |
| `intake.*` | `model: null`, `extraction_temperature: 0.1`, `max_source_chars: 20000`, `unit_system: metric` | Pasted-recipe extraction settings |

### Sidebar controls

- **Chats** — every conversation is auto-saved to `data/chats.db` (first user message creates
  the stored chat and titles it). "New chat" starts a fresh one and keeps the current chat in
  the list; click any chat to resume it with full history (sources panels included) and its
  bound import draft; the 🗑️ button deletes a chat after a confirmation.
- **Ollama model** — populated from the `models:` shortlist in `config.yaml` when present
  (pulled candidates first, unpulled ones labeled `(not installed)`); otherwise from Ollama's
  `/api/tags` with the configured default preselected. The choice applies to the current
  session only.
- **Temperature** — each model gets a fresh slider defaulting to its effective temperature
  (per-model override, else global); the slider overrides per session.
- **Top-K documents** — per-session override of the config value.
- **Search scope** — only retrieve the selected document types. Leave it empty to search
  everything. Counts per type are shown next to each label.
- **Show sources** — toggle the retrieved-chunk panel under each answer.
- **Re-ingest data** — rebuilds the vector store from the current `data_dirs`.

---

## Adding or swapping a model

The model name lives **only** in `config.yaml`. Swapping models requires no code changes.

1. Pull the model into Ollama:

   ```powershell
   ollama pull llama3.1:8b        # or qwen2.5:7b, mistral:7b, …
   ollama list                    # confirm the exact name
   ```

2. Set it in `config.yaml`:

   ```yaml
   model: llama3.1:8b
   ```

3. Restart the app (`streamlit run app.py`). The sidebar dropdown lists the configured model
   and every other Ollama model.

### Curating the candidate list

To make model comparison easy, first fill in the candidate list in `config.yaml` — the
dropdown then shows exactly these models (pulled ones first, unpulled ones labeled
`(not installed)`):

```yaml
model: qwen2.5:7b
models:
  qwen2.5:7b:   { num_ctx: 16384 }
  gemma4:12b:   { num_ctx: 16384 }
  qwen3.5:9b:   { num_ctx: 16384 }
  mistral:7b:   { temperature: 0.2 }   # optional per-model overrides
```

Each key's value may override `temperature` and `num_ctx` for that model; anything not
overridden falls through to the global setting. Delete the `models:` key to go back to
"every model pulled into Ollama". Every answer in the chat records the model that produced
it (`model: … · T=…` under the answer), and switching models mid-conversation flags it —
useful when comparing candidate models side by side.

4. Verify that the configured model is actually serving answers:

   ```powershell
   .venv\Scripts\python.exe tests\verify_model_swap.py
   ```

   It asks the verification question and asserts via Ollama's `/api/ps` that the configured
   model is loaded.

**Notes**

- Pick a **chat** model. Embedding-only models (e.g. `nomic-embed-text`) will appear in the
  dropdown but cannot answer questions.
- `num_ctx: 16384` (16k) fits the multi-turn dialogue plus retrieval context. If you move to a
  larger model or run out of VRAM, lower it — otherwise Ollama may spill to CPU and slow down.
- Check GPU residency with `ollama ps` while generating.

---

## Adding data

Two layers exist:

- `tests/data/` — **test fixtures only** (self-authored docs, sample recipes, reference
  tables). Safe to commit; used by the tests, never ingested in production.
- `collected_data/` — **bulk/third-party output** from collectors; the only production
  ingest source. Gitignored; never commit it.

### Run the built-in collectors

```powershell
python -m collectors                      # every collector listed in config.yaml
python -m collectors --only bjcp,diydog   # a subset
python -m collectors --dest D:\brew-data  # override collect_dest
```

Statuses: `OK` (files written), `SKIP` (source unreachable — fail-soft), `FAIL` (unexpected
error), `MISSING` (configured but no module). Exit code is non-zero only for `FAIL`.

| Collector id | Source | Writes under `collect_dest/<id>/` |
|---|---|---|
| `diydog` | [stuartraetaylor/diydog-beerxml](https://github.com/stuartraetaylor/diydog-beerxml) | `recipes/*.xml` |
| `bjcp` | BJCP 2021 style exports | `bjcp/*.md` (one style per file) |
| `ba` | [Brewers Association](https://www.brewersassociation.org/edu/brewers-association-beer-style-guidelines/) style guidelines | `styles/*.md` (one style per file) |
| `whitelabs` | whitelabs.com public strain pages | `ingredients/yeast-*.md` |
| `wyeast` | wyeast.com public strain pages | `ingredients/yeast-*.md` |
| `omega` | Omega Yeast strain pages | `ingredients/yeast-*.md` |
| `fermentis` | fermentis.com dry yeast pages | `ingredients/yeast-*.md` |
| `brewingtools` | [brewing.tools](https://brewing.tools/charts) open ingredient DB (ODbL 1.0) | `ingredients/hop-*.md`, `ingredients/malt-*.md` |
| `hop_substitutions` | Four public hop-substitution tables, merged | `ingredients/hop-*.md` |

Each collector owns only its own namespace (e.g. `collected_data/bjcp/`), so re-running one never
touches another collector's files or files you placed by hand. Re-running a collector replaces
its own subtree.

### Add a new collector

One source = one class = one file. Nothing in `ingest.py`, `rag.py`, or `app.py` changes.

1. Create `collectors/<resource>_collector.py`.
2. Subclass `DataCollector`; set `id = "<resource>"` and `description`.
3. Implement `collect(self, dest) -> list[Path]`. `dest` is your namespaced directory; write
   canonical files only:
   - `recipes/*.xml` — BeerXML
   - `bjcp/*.md` — one style per file
   - `tables/*.csv` — reference tables
   - `ingredients/{hop,malt,yeast}-*.md`
   - `styles/*.md`
4. Decorate the class with `@register`.
5. Add the id to `collectors:` in `config.yaml`.

Rules: be idempotent (clear your own subtree first), fail soft with `SourceUnavailableError` when
the source is unreachable, stay inside `dest`, and never write raw HTML (normalize to markdown,
see `collectors/web.py`). Full details: [`collectors/base.py`](collectors/base.py) docstring.

### Add your own documents

Point `data_dirs` at any folder and re-ingest — no collector needed:

```yaml
data_dirs:
  - collected_data
  - \\myshare\brew\personal
```

Ingest understands `.md` / `.txt` (one document per file), `.xml` BeerXML (one document per
`<RECIPE>`), and `.csv` (one document per row). Document type is inferred from the type-directory
name (`styles/`, `recipes/`, `bjcp/`, `tables/`) or from the `hop-*` / `malt-*` / `yeast-*`
filename prefix.

After changing `data_dirs`, rebuild the store with `python ingest.py` or the sidebar
**Re-ingest data** button.

---

## Evaluation and tests

### Evaluation suite

[`tests/eval_questions.csv`](tests/eval_questions.csv) holds 29 questions (regression,
refusal, advice, and dosage rows).

```powershell
.venv\Scripts\python.exe tests\run_eval.py                  # ask the model, score, audit citations
.venv\Scripts\python.exe tests\run_eval.py --retrieval-only # top-k sources only, no LLM call
.venv\Scripts\python.exe tests\run_eval.py --personal       # Brewfather rows (enabled + synced DB required)
.venv\Scripts\python.exe tests\run_eval.py --intake         # text-intake rows (no Brewfather needed)
.venv\Scripts\python.exe tests\run_eval.py --import         # conversational import (enabled + synced inventory)
```

`--import` runs the live import/review/edit/discussion sequence in
[`tests/eval_import.csv`](tests/eval_import.csv). It refuses to start when the
integration is disabled or no inventory is synced. Create and re-confirm rows
are **manual Streamlit checks only**: the runner never checks the confirmation
box, enables writes, or calls the Brewfather provider.

Each run writes the answer excerpt and verdict back into the CSV (`actual_excerpt`, `pass_fail`),
so the file always shows the latest baseline. Rows marked `MANUAL` are skipped and need human
review.

CSV columns: `question, expected_keywords, actual_excerpt, pass_fail, notes`.

`expected_keywords` syntax (case-insensitive substring):

- `;` separates **required groups** (all must match)
- `|` separates **alternatives** within a group (any one matches)
- `MANUAL` — not scored automatically

The runner also audits every `[N]` citation and reports per row and in total:

| Verdict | Meaning |
|---|---|
| `OK` | The number is within the 1..k range of documents retrieved this turn |
| `INVALID` | Out of range — an invented citation (retrieved docs are 1..k) |

It also reports citation coverage (how many of the retrieved documents were cited).

The citation audit is console-only and does not change pass/fail scoring.

### Smoke tests

| Script | What it covers | Needs |
|---|---|---|
| `tests/smoke_ingest.py` | Ingestion over the test fixtures (`tests/data/`), per-type counts, contract shape | Nothing (offline) |
| `tests/smoke_retrieval.py` | Store counts, type filter, source shape; exits 0 with `SKIP` if not ingested | Ingested store |
| `tests/smoke_rag.py` | End-to-end answer + scoped retrieval for the Cascade question | Ollama + ingested store |
| `tests/smoke_collectors.py` | Registry, namespace rule, runner statuses, HTML→markdown, archive extraction | Nothing (offline, no real sources) |
| `tests/test_model_selection.py` | `models:` merge, dropdown candidates, switch detection, `get_llm` precedence | Nothing (offline, no Ollama) |
| `tests/verify_model_swap.py` | Config-only model swap is actually served | Ollama + ingested store |

The conversational-import unit suites are standalone offline scripts (no LLM or network):

```powershell
.venv\Scripts\python.exe tests\test_import_intent.py
.venv\Scripts\python.exe tests\test_draft_ops.py
.venv\Scripts\python.exe tests\test_agent_tools.py
.venv\Scripts\python.exe tests\test_import_context.py
.venv\Scripts\python.exe tests\test_import_prompt.py
.venv\Scripts\python.exe tests\test_import_flow.py
.venv\Scripts\python.exe tests\test_no_brewfather.py
.venv\Scripts\python.exe tests\test_write_invariant.py
```

---

## Project layout

```
brew-assistant/
├── app.py                  # Streamlit chat UI
├── rag.py                  # retrieval, prompt, model, streaming
├── chat_store.py           # chat history SQLite: conversations, resume, draft binding
├── ingest.py               # data_dirs → chunks → embeddings → ChromaDB
├── config.py               # config.yaml loader (resolves paths, loads .env)
├── config.yaml             # model, temperature, top_k, num_ctx, data dirs, collectors
├── collectors/             # one collector class per data source
│   ├── base.py             # DataCollector ABC + registry + "how to add" docs
│   ├── __main__.py         # python -m collectors [--only] [--dest]
│   ├── runner.py  web.py
│   └── {diydog,bjcp,ba,whitelabs,wyeast,omega,fermentis,brewingtools,hop_substitutions}_collector.py
├── personal/               # local personal data (SQLite; never embedded)
│   ├── db.py               # schema, connections (WAL), clear-data
│   ├── repository.py       # upserts, queries, drafts, write audit
│   ├── prefetch.py         # deterministic intent classification + context
│   ├── draft_ops.py        # pure validated draft edits, change logs, create validation
│   ├── import_context.py   # fresh draft/plan/coverage/inventory context + gating
│   ├── matching.py         # ingredient identity (aliases, no guessing)
│   ├── stock.py            # deterministic stock coverage + "what can I brew"
│   ├── extract.py          # pasted-text recipe extraction (LLM, validated)
│   ├── plan.py             # deterministic process-plan renderer
│   └── units.py render.py  # unit math; injection-safe rendering
├── integrations/           # the ONLY code allowed to touch the network for data
│   └── brewfather/         # allowlisted client, mapper, sync provider, CLI
├── agent/                  # capability detection + bounded reads/local-draft edit loop
├── ui/                     # chat import, shared create widget, personal panel
├── data/                     # runtime data, all gitignored
│   ├── chroma_db/            # persisted vector store
│   ├── user_data/            # personal SQLite (synced cache + drafts)
│   └── chats.db              # chat history SQLite (conversations + messages)
├── collected_data/           # gitignored collector output (production ingest source)
├── tests/                    # eval CSVs + runner + offline test scripts
│   └── data/                 # committed test fixtures only
│       ├── styles/  ingredients/  recipes/  tables/
├── AGENTS.md                 # conventions for contributors/agents
└── requirements.txt
```

---

## Brewfather personal data (optional)

The assistant can know **your** brewing data — inventory and recipes — through an optional
[Brewfather](https://web.brewfather.app/) sync. Everything stays local: the sync writes into a
local SQLite store (`data/user_data/brew.db`, gitignored), chat reads only that store, and the only
remote write the app can perform is creating one new recipe after an explicit confirmation.

Design decisions and invariants for the personal-data integration are recorded in
[`AGENTS.md`](AGENTS.md) (§6.5–§6.8).

### Setup

1. Enable the integration in `config.yaml` (`integrations.brewfather.enabled: true`).
2. Create an API key in Brewfather (**Settings → API keys**) with **read scopes**
   (`recipes.read`, `inventory.read`) plus `recipes.write` if you want recipe creation.
   Never grant `*.delete` or `inventory.write` — the app cannot use them.
3. Put the credentials in a gitignored `.env` next to `config.yaml` (or in your environment):

   ```text
   BREWFATHER_USER_ID=your-user-id
   BREWFATHER_API_KEY=your-api-key
   ```

4. Sync: the sidebar **Sync now** button, or the CLI:

   ```powershell
   .venv\Scripts\python.exe -m integrations.brewfather.sync_cli --force
   ```

   A sync pulls recipes + the four inventory kinds (paged, capped at 60 requests/run,
   429/`Retry-After` aware) into SQLite. Chat never touches the network.

### What it gives you

- **Inventory-aware chat** — "what hops do I have?", "what was my house IPA?" answered from
  your synced data with a freshness caption (`your Brewfather data · synced 23 min ago · …`).
  Personal facts never get `[N]` citations; missing items are "not tracked in Brewfather",
  never "you have 0 g".
- **Three remote-read tools plus one local-draft exception** — tool-capable models can use
  `search_my_data`, `get_my_recipe`, and `check_recipe_stock`; only conversational import mode
  also binds `edit_draft`, which validates and logs edits to the server-selected local draft.
  The model cannot write to Brewfather or adjust inventory. Models without tool support keep
  the draft/coverage context but cannot edit the draft (no form fallback exists).
- **Conversational recipe import (primary flow)** — paste a recipe and explicitly ask to import
  it. The app extracts it, immediately creates a local draft, computes current stock coverage,
  and lets the model review it as a second brewer. Ask questions, request substitutions, or make
  corrections in chat; every applied edit is echoed and logged. A paste without an import ask is
  discussion-only and creates no draft. With Brewfather disabled there is no chat import/draft
  or inventory reference; with enabled-but-unsynced inventory the draft works with a clear
  "coverage not available" notice.
- **Create-only write-back** — preview the exact current payload → explicit checkbox → one
  `POST /v2/recipes` → audit row (payload hash only). No update, no delete, no inventory
  changes: the code cannot call PATCH/PUT/DELETE on any Brewfather endpoint (enforced by an
  allowlist + an AST test).

### Clearing personal data

The sidebar **Clear personal data** action (typed confirmation) drops the synced tables,
learned ingredient aliases, and local drafts including pasted source text; the hash-only write
audit is kept. Credentials are environment-owned and untouched.

### Privacy

- Brewfather data never leaves the machine: the only network calls are the sync (Brewfather
  API, read scopes + optional `recipes.write`) and the local Ollama server.
- The local cache exists solely to serve your requests in this app (per the Brewfather API
  terms): no export/mirror features, no model training on it, no embeddings over it.
- `data/user_data/` and `.env` are gitignored.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| Sidebar lists only unpulled candidates as `(not installed)` | Those `models:` entries are not pulled in Ollama yet: `ollama pull <name>` (check the exact tag with `ollama list`). |
| Sidebar lists only the configured model | Ollama is not reachable at `http://localhost:11434`. Start it (`ollama serve`, or the Ollama app) and reload the page. |
| `Search scope: run ingestion to enable type filtering` | `data/chroma_db/` is empty or missing — run `python -m collectors` (if you have not yet) and then `python ingest.py`. |
| Answers ignore your new files | Re-ingest (`python ingest.py` or the sidebar button) after changing `data_dirs`. |
| First question is slow | The embedding model (~90 MB) downloads once on first use, and Ollama loads the model on first request. Subsequent turns are faster. |
| Model answers slowly / GPU idle | Check `ollama ps`; if the model reports CPU, reduce `num_ctx` or pick a smaller model. `nvidia-smi` confirms VRAM use. |
| `python -m collectors` prints `SKIP` | The upstream source is unreachable right now (network, site change). Re-run it later — without collected data the store stays empty until `ingest.py` finds some. |
| PowerShell refuses to activate the venv | `Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass` |

---

## Privacy and licensing

- Everything runs locally. The only network access is optional: pulling Ollama models, the
  one-time embedding-model download, and running collectors.
- No telemetry, no external model endpoints, no cloud vector store.
- Do not commit third-party or personal data. `collected_data/` is gitignored by design; the
  test fixtures under `tests/data/` are small self-authored files only.
- Collectors normalize data for personal use. Respect each source's license and terms — e.g. the
  brewing.tools ingredient database is ODbL 1.0.
