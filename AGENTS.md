# AGENTS.md — Home Brewing Assistant

**Purpose:** This file gives any agent working in this repository a shared understanding of the project, stack, and conventions. Always read this file first, then read `BREW_BOT_PLAN.md` for the full plan before making changes.

---

## 1. Project Goal (One Sentence)

Build a **local chat application** that helps home brewers with brewing ingredient knowledge, ingredient substitutions, and beer recipe creation, using **open-source LLMs with RAG** (Retrieval-Augmented Generation).

---

## 2. Primary Source of Truth

**`BREW_BOT_PLAN.md`** — the complete project plan (architecture, stack, roadmap, data sources, model recommendations, open questions).  
This `AGENTS.md` is a quick-reference summary only. If there is a conflict, `BREW_BOT_PLAN.md` wins.

---

## 3. Key Facts at a Glance

| Item | Value |
|------|-------|
| **Working directory** | `C:\Ihar\Projects\brew-assistant` |
| **Deployment** | Local machine only |
| **Hardware** | 32 GB RAM, NVIDIA RTX 3060 (12 GB VRAM), CUDA supported |
| **Tech stack** | Python |
| **Frontend** | Streamlit (recommended; Gradio is the alternative under assessment) |
| **Backend / RAG** | LangChain or LlamaIndex (under assessment) |
| **Model serving** | Ollama (local) |
| **Embeddings** | sentence-transformers (`all-MiniLM-L6-v2` or `BAAI/bge-small-en`) |
| **Vector store** | ChromaDB (local, SQLite + DuckDB) |
| **Data formats** | BeerXML (recipes), plain text / Markdown / CSV (styles, ingredients) |
| **Model class** | 7B class open-source LLM (quantized, fits RTX 3060) |
| **Model swapping** | Must be a config change, not a code change |
| **Privacy** | All data and models stay on the local machine |

---

## 4. Architecture (Summary)

```
User
  │
▼
Streamlit (chat UI)
  │
▼
Python backend (LangChain / LlamaIndex)
  │
├─► Retrieval: ChromaDB ← Embedding model (sentence-transformers)
│       ▲
│       │ Ingestion: BeerXML + text docs → chunks → embeddings → ChromaDB
│       │
├─► Generation: Local LLM via Ollama API (7B quantized, swappable)
│
▼
Answer to user (with source citations)
```

---

## 5. MVP Scope

- Chat UI for brewing questions
- Knowledge about beer styles (BJCP-style guidelines)
- Ingredient substitution help (e.g., "I don't have Cascade hops, what can I use?")
- Recipe creation assistance
- Source citations in answers
- Model selector in UI sidebar
- Re-ingest data button

**Out of scope for MVP:** Fine-tuning, recipe calculator (IBU/ABV/SRM), batch scaling, off-flavor troubleshooting, multi-user/auth.

---

## 6. Conventions for Agents

1. **Read `BREW_BOT_PLAN.md` before writing code.** It contains the full plan, roadmap, and open questions.
2. **Keep the model abstraction.** Do not hardcode a specific Ollama model name in business logic. Use a config/`.env` value so models can be swapped by configuration only.
3. **Python only.** No JavaScript/TypeScript for the frontend unless the stack decision changes.
4. **Local-first.** Do not introduce cloud APIs, external model endpoints, or telemetry that sends data off the machine.
5. **RAG-first.** Do not attempt to cram brewing knowledge into system prompts. Use ChromaDB + sentence-transformers for retrieval.
6. **Chunk by entity type.** One hop per chunk, one recipe per chunk, one style guideline per chunk. Store metadata (`source`, `type`: hop/malt/yeast/recipe/style).
7. **Cite sources.** Answers should reference which document(s) the information came from.
8. **No fine-tuning in MVP.** Tuning means retrieval quality (chunk size, top-K, embedding model) and system prompt adjustments, not model training.

### 6.1 Style disambiguation & citations (decided 2026-11-11)

When the user asks about a beer style that exists in more than one guideline
(e.g., "American Light Lager" in both BJCP and BA):

- The model must NOT merge styles from different guidelines into one answer,
  and must NOT combine their stats (ABV/IBU/SRM/gravity), even if similar.
  Styles from different guidelines are separate entries.
- Instead it replies with a short disambiguation list — one entry per matching
  style, each with the guideline name and a pure 1–2 sentence description
  (no key-stats block), cited once on the name line, ending with a clarifying
  question ("Which style are you interested in?").
- After the user picks a style, the answer covers only that one document.

Citation density:
- One [N] citation per paragraph/section (at its end), not after every sentence.
- The substitution-list rule (one citation on the intro sentence, none per
  list item) stays unchanged.

Implementation notes:
- Deterministic disambiguation (rag.py, "Deterministic style disambiguation"):
  the multi-guideline list is generated in CODE, not by the LLM. Prompt-only
  disambiguation proved unstable across models (placeholder echo, copied
  example wording, dropped entries, merged stats over 5 prompt variants).
  `style_disambiguation_matches()` matches a question against style docs
  (types `style`/`bjcp_style`) whose TITLE covers every content token of the
  question (stopwords removed, naive singulars); with 2+ matches,
  `disambiguation_reply()` emits the fixed list (title line + guideline +
  one [N] retrieval-order citation, then 1-2 pure prose sentences from the
  doc — BJCP "Overall impression" section preferred) ending with
  "Which style are you interested in?". `ask()`/`stream_answer()` return it
  directly; the LLM answers only after the user picks a style.
- Guideline origin is path-derived in `rag.py` (`guideline_of`: `bjcp/` →
  BJCP, `ba/` → BA) and shown in the context block header
  `(type: ..., guideline: BA)` plus the sources panel, so the model can
  disambiguate without guessing from file paths. No re-ingestion required;
  explicit `guideline` metadata in the collectors + re-ingest is the future
  option if path-derivation proves fragile.
- BA styles are labeled "Style guidelines (BA + repo)" in the sidebar scope
  (previously the generic "Style docs (repo)").
- Known follow-up: disambiguation relies on retrieval fetching BOTH guideline
  docs in top-K. If one routinely drops out, add per-guideline coverage for
  style queries (out of scope for now).
- Unit tests: tests/test_style_disambiguation.py (fake docs, no LLM).
- Eval: "Tell me about American Light Lager." in `tests/eval_questions.csv`
  asserts both styles listed separately, one citation each, no merged stats,
  ends with a clarifying question.

---

### 6.2 Two-tier answer policy (decided 2026-11-22)

The assistant is a colleague, not a search box. The old prompt-only rule
"answer ONLY from context" made it refuse opinion/synthesis questions
("which hops for a hoppy saison?") and hide the *why* behind grounded
answers (S-04 "starter" → bare rehydration steps, with no explanation that
dry yeast needs no starter).

- `SYSTEM_PROMPT` (rag.py) defines two modes:
  - FACTUAL (numbers, product specs, style stats, substitution tables,
    recipe contents): RAG-only, verbatim quoting, canonical refusal
    ("I don't have that information.") when the docs lack the answer.
  - ADVICE (opinions, comparisons, "which X should I use", troubleshooting,
    "how do I"): model knowledge + context grounding, real recommendation
    required; general knowledge carries no citation and is never presented
    as a document fact; document/general-knowledge contradictions resolve
    in favor of the documents.
- NUMBER SAFETY is global (both modes): no summing/averaging/scaling or
  computing IBU/ABV/SRM; no invented numbers as document facts; off-topic
  (non-brewing) questions still refuse with the canonical phrase, and the
  UI still hides sources for refusals (`is_refusal` unchanged).
- Deliberately rejected — local-first stays a HARD constraint
  (reconfirmed 2026-11-22): web search, and an OpenAI sub-agent escalation
  for "unsure" cases. Local Q/A logging for a future eval/fine-tuning
  dataset: proposed, deferred (separate task).
- Eval: two regression rows appended to tests/eval_questions.csv (hoppy
  saison advice, S-04 starter) — need a live eval re-run. Refusal rows
  must keep refusing: Maris Otter substitution (row 10), chocolate malt
  (12), IBU calculation (13), Dead Pony Club mash pH (24).
- tests/test_refusal.py unchanged (phrase + detector untouched).

Follow-up fixes, same day (2026-11-22) — "how many packs of S-04 for 19 L
at OG 20 °P" still refused with the two-tier prompt in place. Three stacked
causes, all fixed:

1. Retrieval pin gap: `_PART_TOKEN_RE` required 2+ letters before the code,
   so Fermentis single-letter codes (S-04, T-58, K-97, E-30, W-34/70) never
   pinned — even with "S-04" in the query the doc fell out of top-8
   (verified: top-8 was all White Labs/Wyeast/recipes). Regex now allows
   1+ letters; tests/test_part_number_retrieval.py covers S-04/T-58/K-97.
2. Collector gap: Fermentis pages state pack sizes ("Available in 11,5g –
   100g – 500g and 10kg packaging.") but the collector dropped the line.
   New `packaging` field → rendered as a "Packaging:" Key Specs bullet.
   Requires re-collect (python -m collectors) + re-ingest.
3. Prompt gap: NUMBER SAFETY forbade the dosage arithmetic. New exception:
   one rate stated verbatim in the context × the user's own batch volume,
   with the arithmetic shown (19 L = 0.19 hl; 50-80 g/hl × 0.19 hl =
   9.5-15.2 g), rounded to a practical amount. IBU/ABV/SRM formulas stay
   forbidden. Eval row added (naming S-04 — a history-free "this yeast"
   cannot be resolved and should ask a clarifying question).

---

### 6.3 Dialogue history (decided 2026-11-22)

Normal use is a dialogue: discuss a style, then ask "Which yeasts might be
good for this style?". Two layers make that work:

- Generation: the LLM sees recent turns (max_history_turns + token budget,
  app.py passes full history; caption shows "history: N of M turns").
- Retrieval: `expand_query` re-injects the last MAX_QUERY_TURNS (3) USER
  turns into the retrieval query, so deep anaphora resolves ("this style"
  named 2+ turns back, with anaphoric turns in between). Assistant turns
  are excluded on purpose: their wording biases retrieval toward what was
  already shown. Part-number pinning fires on codes from any injected turn.
- Short selector follow-ups (<30 chars, "The BJCP one.") retrieve by the
  last user turn alone (replaced, not appended).
- Tests: tests/test_expand_query.py (offline). Verified live: 3-turn
  saison dialogue retrieves 8/8 saison yeasts on every turn.

---

### 6.4 Thinking models & style pinning (2026-11-22)

gemma4:12b produced "silent" answers — nothing (not even the refusal
phrase) next to a populated sources panel. Two causes, both fixed:

- Thinking models: Ollama streams hidden `thinking` tokens separately;
  langchain-ollama surfaces them as EMPTY chunks, and reasoning can spend
  the entire remaining context window, leaving zero visible tokens.
  `get_llm` now passes `reasoning=model_settings(...)` — global
  `reasoning: false` in config.yaml (per-model override possible).
  Verified: 1117 empty chunks -> 2 with reasoning disabled.
- Never render silence: `ask()`/`stream_answer()` fall back to the
  canonical refusal phrase when the model's answer is empty/whitespace, so
  the UI hides sources and shows a sane reply instead of nothing.
- Style docs crowded out of retrieval: "Tell me about English IPA."
  retrieved 8/8 recipes (their "Style: English IPA" lines match the
  question better than the guideline doc). `style_title_docs()` pins style
  docs whose TITLE covers every content token of the query (same rule as
  the disambiguation matcher, over the whole store, capped
  MAX_STYLE_PINS=4). Part-number pins keep priority; both respect a type
  scope filter. Disambiguation now fires deterministically for multi-
  guideline matches (closes the AGENTS.md 6.1 follow-up "per-guideline
  coverage for style queries"). Tests: tests/test_style_pins.py.

---

### 6.5 Personal brewer data & Brewfather (implemented 2026-11-29)

Design: `PERSONAL_DATA_PLAN.md` (authoritative for scope/architecture);
implementation: `PERSONAL_DATA_IMPLEMENTATION_PLAN.md`. Optional integration —
public chat works unchanged with `integrations.brewfather.enabled: false`
(the shipped default).

State:
- Local store: `data/user_data/brew.db` (gitignored, WAL, `personal/db.py` +
  `personal/repository.py`). Synced recipes + derived ingredient rows +
  inventory, `sync_state`/`sync_runs`, `ingredient_aliases`, `recipe_drafts`,
  `write_audit`. Soft deletes; a failed sync pass touches nothing.
- Sync: `integrations/brewfather/` — allowlisted client (the only non-GET is
  `POST /recipes`, and only with `allow_writes: true`), mapper, provider
  (TTL + per-resource transactions + soft delete), subprocess CLI
  (`python -m integrations.brewfather.sync_cli [--force]`). Credentials in
  env/.env (`BREWFATHER_USER_ID`/`BREWFATHER_API_KEY`), never in git/config.
- Chat: `personal/prefetch.py` classifies the question (keyword sets + last 3
  user turns) → inventory | recipe_lookup | stock_check | create; the
  rendered context is `<user_data>`-wrapped (citation-shaped brackets
  neutralized, `personal/render.py`), capped by
  `agent.personal_context_max_chars`; public top_k drops to
  `agent.personal_top_k_cut` while personal data is present.
- Prompt: `rag.PERSONAL_DATA_RULES` appended ONLY when personal data exists —
  no personal text → the message list is byte-identical to the old prompt
  (asserted by tests/test_personal_prompt.py). Personal facts never get [N];
  missing items are "not tracked in Brewfather", never "0 g".
- Tools: `agent/capabilities.py` (POST /api/show probe; explicit
  `models.<name>.supports_tools` override wins) + `agent/tools.py` (three
  remote-read tools: search_my_data, get_my_recipe, check_recipe_stock)
  + `agent/loop.py` (bounded by `agent.max_tool_steps`; two invalid calls in
  a row degrade the session). No remote write/sync/create tool exists; the
  only model-write exception is the validated active local draft (§6.6).
- Intake: paste (chat or Import view) → `personal/extract.py` (one LLM call,
  strict JSON, one repair retry; grounded-only, missing stays null,
  suggestions separate) → `personal/units.py` (deterministic metric
  conversion, originals kept, household units raw+flagged) →
  `personal/plan.py` (deterministic plan; gaps read "not stated") →
  chat review flow (the Import tab was deleted 2026-12-08, see §6.8).
  Chat paste: proposal + "Review draft";
  the DB draft is created only when the user opens the review.
- Write-back: create-only. Preview → checkbox → ONE `POST /v2/recipes` →
  `write_audit` (hash only) → id shown. 'pending' claim guards double
  submit; a failed POST keeps the draft. No PATCH/PUT/DELETE path exists
  (AST test). No equipment anywhere (out of scope, like batches).
- Matching: `personal/matching.py` — normalize → alias → token-subset (only
  over provenance words) → difflib ≥ 0.88 with a distinctive token; else
  unmatched (never a guess). Learned aliases still feed stock coverage; the
  explicit-confirm UI (former Import tab picker) was removed 2026-12-08
  (§6.8), so no new aliases can be learned from the UI until a chat confirm
  exists. Stock coverage `personal/stock.py`: covered/short/untracked/
  unit_mismatch; lots sum with the alpha spread flagged; "what can I brew"
  ranks by gaps.

Tests (offline, no network/LLM): tests/test_personal_db.py,
test_brewfather_client.py (client+provider over a fake transport),
test_brewfather_mapper.py, test_personal_prefetch.py, test_personal_prompt.py
(disabled-mode byte-identity gate), test_model_capabilities.py,
test_agent_tools.py, test_ingredient_matching.py, test_stock_check.py,
test_unit_conversion.py, test_process_plan.py, test_recipe_detection.py,
test_recipe_draft.py, test_recipe_text_intake.py, test_write_invariant.py.
Eval: `tests/run_eval.py --personal` (needs enabled + synced DB; MANUAL rows)
and `--intake` (runs live extraction; no Brewfather needed). Regression gate:
with the integration disabled the whole existing suite behaves unchanged.

Invariants (all enforced in code + tests): no update/delete of Brewfather
data; the model cannot write; no network in the chat path; no personal data
in Chroma; no secrets in logs/DB; Brewfather optional; clear-personal-data
drops synced tables + aliases + drafts (audit kept by default).

---

### 6.6 Conversational recipe import (implemented 2026-12-06)

Plan: `IMPORT_REWORK_PLAN.md`. Chat is the ONLY import surface; the Import
recipe view and `ui/import_tab.py` were deleted (2026-12-08, §6.8).

- Deterministic routing (`ui/chat_import.py`): recipe + `prefetch.import_ask`
  starts import ONLY with Brewfather enabled; a paste without an ask is
  discussion-only; active-draft create intent bypasses retrieval/LLM. A pasted
  "add this recipe to Brewfather" with no active draft starts import first.
- Start: selected-model extraction (existing repair retry) → immediate SQLite
  draft (`create=True` + `init_db`, so enabled/no-sync works) → fresh
  `personal/import_context.py` (draft + deterministic plan + coverage +
  inventory) → normal streaming loop with `rag.IMPORT_MODE_RULES`.
- Discussion uses separate wrapped `recipe_text`, never `personal_text`, so no
  personal rules/records/inventory leak into the no-Brewfather path.
- Edits: the fourth tool `edit_draft` is bound ONLY with a server-injected
  active `draft_id`. `personal/draft_ops.py` validates per-kind fields/ranges/
  names and kind-specific units (hops g, fermentables kg). Spec + `ops_log`
  save in one transaction. Created/pending drafts reject edits. Every applied
  change has a deterministic visible echo. The model MAY edit that one local
  draft; this is the sole exception to "model tools are read-only" — it still
  cannot write remotely or choose a draft id.
- Context/gating: enabled + inventory gives full coverage; enabled + no
  inventory keeps drafts/create with "coverage not available"; disabled means
  discussion-only in chat, with no local drafts and no DB creation (the tab
  fallback was deleted, §6.8). Tools off /
  unsupported models keep import context but show a switch-model hint and
  never probe capabilities just to skip tools.
- Create: `ui/create_widget.py` is the ONLY preview/confirm implementation
  (chat only). It compares the reviewed payload with the current stored draft,
  validates current values, uses the pending claim, audits hash-only, and
  recovers provider-construction/POST failures. The model never calls it.
  Re-ask after creation returns the existing id/no-op. No PATCH/PUT/DELETE or
  inventory adjustment was added.
- Migration: schema v2 adds nullable `recipe_drafts.ops_log` via idempotent
  PRAGMA + ALTER; import/edit setup calls `init_db` before first use.
- Tests (offline): test_import_intent.py, test_draft_ops.py,
  test_import_context.py, test_import_prompt.py, test_import_flow.py,
  test_no_brewfather.py, plus extended test_agent_tools.py,
  test_personal_db.py, test_personal_prompt.py and test_write_invariant.py.
  Run each with `.venv\Scripts\python.exe tests\test_*.py` (individual file,
  not the wildcard) and run the full standalone-script loop for packet gates.
- Eval: `.venv\Scripts\python.exe tests\run_eval.py --import` requires enabled
  Brewfather + actual synced inventory. Live review/edit/discussion rows run;
  create/re-ask rows are MANUAL UI checks and the runner never confirms or
  calls a provider. Live eval results are not claimed by offline test runs.

Hard regressions: `extra_rules=None`/`recipe_text=None` prompt byte identity;
ordinary public chat and retrieval unchanged; no personal data in Chroma; no
Brewfather update/delete; no model-initiated remote write; no auto-create in
chat/eval. Exact preview == confirmed POST payload or no write occurs.

#### Import style pin (added 2026-12-12)

Reported with the "Just Lite American Lager" paste: import turns retrieved
with the WHOLE pasted recipe as the query under `personal_top_k_cut` (4), so
style-guideline docs never reached the sources panel — ingredient docs
sharing literal strings with the paste ("Hallertauer Mittelfrüh", "WLP001",
"pilsner") always outranked them, and `style_title_docs` could not fire on a
full recipe paste (the title rule needs every query token inside one style
title). Existing store docs (BJCP 1A/1B, BA American-Style (Light) Lager)
were correct; only retrieval never fetched them.

- Deterministic one-doc pin: `rag.tightest_style_doc` matches style docs
  whose TITLE covers every token of the detected style phrase, ranked by
  FEWEST extra title tokens (so "American Lager" pins the actual American
  Lager guideline, never the Amber/Dark/India Pale/Light variants that
  merely contain both words), then closest title string (difflib), then
  store order. `_pin_query_tokens` adds lite→light normalization (US names
  say "Lite"). `rag.import_style_doc` takes a candidate list in priority
  order and returns the first match.
- Candidates from `personal/import_context.style_pin_candidates(spec)`:
  the draft's detected `style` field first (the extractor's guess is
  ACCEPTED by design — the pinned guideline shows the style the model
  chose), then trailing word windows of the recipe name (max last 4 words)
  when the style field is absent or matches nothing ("Just Lite American
  Lager" → "Lite American Lager"). No match anywhere → no pin; never a
  guess.
- Wiring (app.py): both import call sites (import_start and
  import_conversation) pass `import_style_candidates`; `_answer_question`
  merges the single pin via `rag.merge_pinned` after `retrieve`, scoped by
  the sidebar type filter. Ordinary public chat/discussion retrieval is
  unchanged. One pin on purpose (user decision): 4 slots stay mostly for
  ingredient docs; if the brewer corrects the style via `edit_draft`
  (style is a header field), the post-edit refresh (below) re-pins the
  corrected guideline in the SAME turn.

- Prompt: one added line in `rag.IMPORT_MODE_RULES` tells the model a
  style-guideline doc may be pinned to the draft's style, to cite it [N]
  and to flag a wrong style for the brewer to correct. Import prompts
  only; public path byte-identity gates hold.
- Verified live against the real store (2026-12-12): style "American
  Lager" pins BA `826-american-style-lager.md`; corrected "Light American
  Lager" and the name-only fallback both pin BA
  `827-american-style-light-lager.md`.
- Tests: test_style_pins.py extended to 11 (tightest ranking, light/lite,
  scope filter, no-match, candidate priority); test_import_context.py
  gained the style_pin_candidates test (now 7 tests). Full standalone loop
  green (32 files). Live import eval (`run_eval.py --import`) not re-run:
  MANUAL rows need a live UI session.

#### Post-edit context refresh (same day, fixes "source is still old")

The style correction exposed a second gap: the pin (and the whole import
context) was built BEFORE the agent loop, and the edit happens INSIDE the
loop — so on the very turn that changed the style, the final generation
still reviewed the PRE-edit draft and the sources panel showed the
pre-edit guideline (`826-american-style-lager.md` after
"changed header style: American Lager → American Light Lager").

- `agent/loop.py` now takes `refresh=` — a no-arg callback invoked after a
  step that applied draft change(s) (delta on `result.changes`), BEFORE the
  next generation. It returns `(personal_text, docs)` rebuilt from the
  updated draft, or None (failure → keep the pre-edit context, never
  break the turn). `_replace_human_context` rebuilds only the LAST
  HumanMessage (context+question) in place; history and ToolMessages stay,
  so the tool exchange survives. `LoopResult.docs` carries the refreshed
  docs back; app.py recomputes `sources` from them, so the sources panel
  matches what the final generation actually saw (citation numbering
  stays honest — no post-hoc swap of an already-generated answer).
- app.py callback `_import_context_refresh`: rereads the draft, rebuilds
  `import_context.build` (fresh draft summary + coverage — fixes stale
  coverage after ANY edit, not just style), removes the old pin by
  source, re-pins via `import_style_doc(style_pin_candidates(updated
  spec))`. A style that no longer matches anything drops the old pin
  instead of keeping the wrong guideline.
- `rag.human_turn_content` extracted from `_build_messages` (byte-identical
  strings; the shared builder is the refresh's single source of truth).
  Read-only tool steps never refresh; the event line "context refreshed
  after draft change" shows in the UI status.
- Guideline preference (added after the first live re-test — the brewer's
  "Change the style to American Light Lager from BJCP" still pinned the BA
  doc, which ranks tighter than BJCP "1A American Light Lager"):
  `rag.style_guideline_preference(prompt)` parses a standalone "BJCP"/"BA"
  mention in the CURRENT user turn (import turns only; "BA" can also mean
  barrel-aged — accepted, the preference only reorders tight matches and
  never invents a pin). `tightest_style_doc(..., guideline=)` searches the
  tightest match within that guideline first, falling back to all
  guidelines when it has no such style. `_pin_query_tokens` also drops
  guideline names, so a style VALUE like "American Light Lager (BJCP)"
  still matches a title. The preference applies to the initial pin AND the
  post-edit refresh. Verified live: "from BJCP" pins BJCP
  `1a-american-light-lager.md`; no mention still pins BA `827-...`.
- No-op edits (same trigger — the echo read "changed header style:
  American Light Lager → American Light Lager"): `draft_ops.is_noop`
  compares the TARGETED field semantically (plain `before == after` never
  fires because `apply` refreshes `missing_fields` bookkeeping;
  update_line compares amount+unit or the field value). `_edit_draft`
  returns "no change: the draft already had these values; nothing was
  saved" + the current summary, persists NOTHING, writes no ops_log entry,
  and records no applied change (so no refresh fires either). The model
  can then answer the actual request (e.g. the BJCP question) instead of
  re-echoing.
- Tests: test_agent_tools.py +4 total with the refresh trio (refresh
  rebuilds the human turn before the final generation and sets
  result.docs; refresh failure keeps the pre-edit context; read-only
  steps never refresh) plus the no-op edit test; test_style_pins.py
  extended to 16 (preference parsing, BJCP-over-tighter-BA, "(BJCP)"
  suffix in the style value, guideline fallback). Full standalone loop
  green (32 files). Live import eval still not re-run (MANUAL UI rows).

---

### 6.7 Agent loop answer reuse (fixed 2026-12-07)

In tool mode the loop's bound-tools invoke returned a complete answer with no
tool calls, but the caller streamed a SECOND generation over the finished
message list. A fresh completion after a trailing assistant message is a
continuation request, not a new answer — observed live (2026-12-07, import
review turn): qwen2.5:7b and qwen3.5:9b collapsed into the canonical refusal
echo ("an answer and after responded with I don't have that information"),
mistral:7b hallucinated "I've made the suggested changes" with zero applied
changes, gemma4:12b happened to re-answer well (masking the bug). The same
double generation fired on every personal-data question, not just import.

Fix: `LoopResult.final_text` — the loop sets it from the no-tool-call
response (`rag.text_of` flattens part lists); the caller (app.py) reuses it
via `rag.finalize_answer` (shared citation normalization + never-render-
silence guard) instead of re-generating. Steps exhausted, degraded sessions,
and early returns (tools off, no personal context) leave `final_text=None`
and the caller streams as before. Side benefit: such turns now cost one
generation instead of two. Tests: tests/test_agent_tools.py (reuse, post-
tool reuse, early-return streaming), tests/test_refusal.py (finalize_answer).

---

### 6.8 Import recipe view deleted — chat-only UI (2026-12-08)

Decision: all work happens in chat; the second view is gone.

- Deleted: the "Import recipe" view switch (`st.pills` in app.py) and
  `ui/import_tab.py` (the form editor: header form, suggestion checkboxes,
  ingredient data-editors, manual save, manual stock-check button, resume
  list, alias picker). `ui/create_widget.render` lost its `surface` param
  (chat only).
- Deliberately dropped with the tab (user decision 2026-12-08):
  - Local-only draft editing with Brewfather DISABLED. Disabled mode stays
    discussion-only: `chat_import.import_start` still raises
    `ImportUnavailable`, no drafts, and no code path creates
    `data/user_data/brew.db` (the tab's `db.init_db_file()` was it).
  - Draft resume list. An uncreated draft is unreachable after an app
    restart until the planned conversation-history feature; `repository.
    list_drafts` stays (DB surface + tests) with no UI caller.
  - Alias-learning UI (unmatched ingredient → explicit confirm). Matching
    logic, `ingredient_aliases`, and `repository.add_alias/list_aliases` are
    kept; previously learned aliases still feed coverage. No new alias can
    be learned from the UI until a chat confirm exists.
- Message rewrites (pointing at the tab is now wrong):
  `chat_import._no_draft_message` (disabled branch),
  `chat_import.tools_off_hint` ("switch to a tool-capable model"),
  `prefetch.create` intent context (points at chat import first),
  `draft_ops` duplicate-line error ("rename one of the duplicate lines
  first").
- Tests: test_write_invariant imports `build_payload`/`create_draft_in_
  brewfather` from `ui.create_widget`; test_import_flow drops `surface=`;
  test_no_brewfather asserts the new hint phrase. Hard invariants unchanged:
  disabled-mode discussion-only, no update/delete, no model-initiated remote
  write, prompt byte-identity gates.

---

### 6.9 Data folder layout (2026-12-08)

- `tests/data/` holds ALL committed fixtures (styles/ingredients/recipes/
  tables, moved from the old `data/`). They are used ONLY by tests
  (`tests/smoke_ingest.py` FIXTURE_DIR) and are NOT part of production
  ingest: `config.yaml: data_dirs` is `[collected_data]` alone. A fresh
  setup must run `python -m collectors` before `ingest.py` yields a usable
  store. Legacy `data_dir` key points at `tests/data` (test sweep in
  test_write_invariant still covers it).
- Runtime stores moved under `data/` (all gitignored):
  `chroma_dir: data/chroma_db`, `user_db: data/user_data/brew.db`
  (`personal/db.py` DEFAULT_DB matches). The existing store and brew.db
  were MOVED, not re-created — no re-ingest or re-sync was needed.
- The `<user_data>` prompt envelope tag (personal/render.py) is unrelated
  to the folder and unchanged.
- README quickstart/structure/data-policy sections updated accordingly.

---

### 6.10 Chat history & conversation resume (implemented 2026-12-12)

Plan: superseded by this section (the plan file was removed after
implementation; the decisions below are the record). Previously `st.session_state.messages` was the
only conversation store — a restart, tab close, or "Clear chat" lost the
whole dialogue. Now every conversation is persisted locally and resumable
from the sidebar.

State:
- Store: `chat_store.py` (repo root) over a SEPARATE SQLite file
  `data/chats.db` (`chat_db` in config.yaml + config.py path resolution;
  new `SCHEMA_VERSION = "1"`). Same patterns as `personal/db.py`
  (short-lived connections, WAL, idempotent schema), but the chat DB is
  created automatically on first use — chat history is core UI, not an
  opt-in integration. Deliberately NOT inside brew.db: "Clear personal
  data" must never delete chats (separate file, separate concern).
- Schema: `conversations(id, created_at, updated_at, title, draft_id)` +
  `messages(id, conversation_id FK CASCADE, role, content, payload_json)`.
  Assistant extras (sources, scope, model, temperature, refused,
  personal_records, personal_caption) live in `payload_json`;
  `get_messages` merges them back so loaded dicts equal the
  `st.session_state.messages` shape (no UI mapping layer). Content already
  embeds the deterministic prefix + applied-changes block. Hard deletes
  (no soft-delete machinery for an append-only local log).
- Titles: auto-set from the FIRST user message (truncated 60 chars, "…"),
  never overwritten later; no LLM titling.
- Save policy: auto-save every turn. Conversations are created lazily on
  the first user message (`_ensure_conversation`) so idle opens never
  pollute the list. Store failures (sqlite3.Error/OSError) degrade to the
  previous in-memory chat with `st.error` — never a hard failure.
  PR-review hardening: `list_conversations` degrades to `[]` on ANY store
  error (missing, schema-less 0-byte, or corrupt file — the sidebar is the
  first store call the app renders and `app._render_chat_list` wraps it
  again); `_load_conversation` additionally catches ValueError so a corrupt
  `payload_json` (json.JSONDecodeError) hits the same degrade path; WAL
  sidecars are gitignored via `data/chats.db*`.
- UI: sidebar "Chats" section at the TOP (above Settings): "➕ New chat"
  (keeps the current chat saved, starts fresh — replaced the old
  "Clear chat" button), list rows (title button + per-row 🗑️ delete with
  two-step confirm, tooltip shows humanized saved age via
  `personal.render.humanize_age`), click loads the chat and reruns.
- Resume (`apply_loaded_conversation(state, chat_id, messages, binding)`,
  pure function — tests pass a plain dict): sets `conversation_id`,
  replaces `messages`, restores `import_draft_id` from
  `conversations.draft_id` (closes the §6.8 draft-resume gap; `_session_
  draft` already pops a dangling binding after Clear personal data), and
  pops the session-only keys `create_preview`, `discussed_recipe`,
  `tools_degraded`, `import_source`, `confirm_delete_chat`. The draft
  binding is written at import-start (`_persist_draft_binding`).
- Prompt construction is untouched: restored messages feed
  `expand_query`/`history_turn_count` exactly like live ones, so the
  §6.5/§6.6 prompt byte-identity gates hold. Retrieval still re-runs per
  turn; nothing about ChromaDB changes.
- Tests (offline, no network/LLM): tests/test_chat_store.py (CRUD, title,
  binding, payload round-trip, cascade delete, missing-db behavior) and
  tests/test_chat_resume.py (restore glue, save→load equality, binding
  restore, stale-key reset). Full standalone loop green.

Invariants: chats.db is never touched by clear_personal_data; no new
network path (chat_store is local-only, offline tests); no model-initiated
write surface; deleting a chat removes its messages (cascade) and, when it
was open, resets to a fresh chat.

---

### 6.11 Stated-metric amounts & display rounding (fixed 2026-12-12)

Import drafts showed over-precise converted numbers that contradicted the
source text the brewer pasted: "5 gallons (19 liters)" → draft "batch
18.9271 L", "3.1 lb (1.4 kg)" → "1.4061 kg", "1 oz (28 g)" → "28.35 g".
The math was correct; the bug was WHICH written value was used. The old
extraction rule "dual-unit lines: extract the primary (first) value" made
the model return the imperial side and the converter then transformed it,
discarding the metric value the author already stated.

- Prompt (`extract.EXTRACT_SYSTEM`): dual-unit lines now extract the
  METRIC value when the line states one; the first value only when no
  metric value is stated; the whole source text goes to "original".
- Deterministic backstop (same-day fix pattern: prompt-only is unstable):
  `units.stated_metric(original, target)` re-parses the stored source
  text for `number unit` pairs and returns the first metric pair on the
  requested dimension/scale ("L"/"kg"/"g"/"°C"); exact scale shifts only
  (454 g -> 0.454 kg), stated values never rounded. Applied to
  ingredient lines (`extract._convert`), `batch_size_l` (`_validate`),
  and mash/sparge water (`_convert_length_field`). Gated by
  `is_convertible` (AAU/cup/pkg lines never trigger it — "(12 g)" after
  a 1.5 AAU amount is a computed equivalent, not the primary) and
  `is_metric` (already-metric extractions are untouched). Marked
  converted=False: the value is as written, nothing was converted.
- Schema: `original` added to batch_size, mash.water, sparge.water so
  the backstop can see the parenthetical for scalar fields.
- Rounding policy (`units.sensible_round`): genuine conversions now
  round for display — L/kg 2 decimals, g 1 decimal, °C 1 decimal — with
  a small-value guard (coarse rounding that would distort a value by
  >5% keeps finer precision; 0.005 kg must not become 0.01 kg).
- Tests: test_unit_conversion.py (stated_metric/is_metric/is_convertible/
  sensible_round), test_recipe_text_intake.py (fixture uses the new
  prompt contract; batch/water backstop test), updated rounding
  assertions in test_draft_ops.py and test_write_invariant.py. Full
  standalone loop green (32 files).
- Verified live (2026-12-12): the three reported examples extract as
  batch 19.0 L, pilsner 1.4 kg, Hallertauer Mittelfrüh 28.0 g, mash
  67.0 °C verbatim.

---

## 7. Recommended Immediate Next Steps

1. Install Ollama and pull a 7B model (e.g., `llama3.1:8b` or `qwen2.5:7b`) to verify it runs on the RTX 3060.
2. Gather initial data: 1–2 public BeerXML recipe files + BJCP style guide text.
3. Decide frontend: Streamlit vs. Gradio.
4. Decide RAG framework: LangChain vs. LlamaIndex.
5. Scaffold initial `app.py` + ingestion script.

---

## 8. Open Questions (Do Not Assume Answers)

- [ ] Streamlit vs. Gradio for the frontend?
- [ ] LangChain vs. LlamaIndex for RAG orchestration?
- [ ] Which 7B model to start with?
- [ ] Exact public data sources for BeerXML recipes and hop/malt references?

Resolve these with the user before implementing.

---

## 9. File Layout (Expected, Not Yet Enforced)

```
brew-assistant/
├── AGENTS.md                 # this file
├── BREW_BOT_PLAN.md          # full project plan
├── app.py                    # Streamlit chat UI (to be created)
├── ingest.py                 # data ingestion → ChromaDB (to be created)
├── config.yaml / .env        # model name, temperature, paths (to be created)
├── data/                     # runtime data, gitignored (chroma_db/, user_data/)
├── collected_data/           # gitignored collector output (production ingest source)
└── tests/                    # test questions + pass/fail tracking
    └── data/                 # committed test fixtures only (BeerXML, text, CSV)
```

---

## 10. How to Verify You Understand the Project

Before making changes, you should be able to answer:
- Where is the full plan stored? → `BREW_BOT_PLAN.md`
- How is the LLM served? → Ollama (local)
- Where do embeddings live? → ChromaDB
- Can the model be swapped without code changes? → Yes, via config
- Is this a cloud or local application? → Local only
- What is the MVP feature set? → Chat + styles + substitutions + recipe help + citations
