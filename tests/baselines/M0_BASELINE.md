# M0 baseline and embedding acceptance gate (2026-12-20)

Environment: Windows, Go 1.27.5, Node 25.0.0 / npm 11.6.2, Ollama 0.40.23,
chat model `qwen2.5:7b`, production corpus `collected_data/` (1,774 docs →
1,811 chunks; 35 split docs, 75 capped at 2,600 chars, longest 2,592).
Retrieval conditions: `top_k: 8`, all search types, no deterministic
pins/disambiguation in the retrieval gate (pure embedding/index comparison;
M2 re-runs the same golden set with pins and disambiguation added).

## Golden set

`tests/retrieval_golden.json` — 27 non-MANUAL rows of `tests/eval_questions.csv`
(1-based rows 1–10, 12, 14–29). 25 rows are retrieval-scored (R = 25);
off-topic rows 24 (FIFA) and 25 (distilling still) remain in the end-to-end
gate only. Required source IDs were verified against `collected_data/`.
Row 18 (`tables/ingredient-substitutions.csv`) is a known corpus gap: that
table exists only in `tests/data` fixtures, so BJCP 8A (the corpus doc that
links Vienna with Munich malt) is recorded and noted as the gap.

Metric definitions (frozen in `tests/retrieval_gate.py`):
Hit@8 = at least one required source in top 8; required-document Recall@8 =
macro mean over R of `|retrieved ∩ required| / |required|` (micro also
reported); per-row loss = baseline hit → candidate miss.

## Retrieval acceptance gate

| Backend | Hit@8 | Recall@8 macro (micro) | Result |
|---|---|---|---|
| Python reference Chroma + `all-MiniLM-L6-v2` (baseline) | 17/25 (68.0%) | 0.4946 (0.3182) | baseline |
| Go + `embeddinggemma-2:270m` (768d, gen 1) | 22/25 (88.0%) | 0.6963 (0.5114) | **FAIL** — row 8 per-row loss |
| Go + `qwen3-embedding:0.6b` (1024d, gen 2) | **25/25 (100%)** | **0.8548** (0.5795) | **PASS** |
| Python independent index + `qwen3-embedding:0.6b` | 25/25 (100%) | 0.8548 (0.5795) | Go/Python parity **PASS 27/27**, max score diff 2.89e-15 (tol 1e-4) |

Decision: `embeddinggemma-2:270m` failed the plan's retrieval gate, so the
planned Fallback 1 `qwen3-embedding:0.6b` is adopted in `config.yaml`
(`knowledge.embedding_model`, 1024 dimensions, `generation_id: "2"`,
Qwen3 query instruction template, raw document template). Evidence files:
`m0_minilm_retrieval_baseline.json`,
`m0_retrieval_gate_embeddinggemma_rejected.json`,
`m0_retrieval_gate_qwen3.json`.

## End-to-end gate (Python reference oracle, temperature 0)

`tests/m0_eval_gate.py` runs the 27 non-MANUAL rows (rows 11 and 13 are
MANUAL and excluded) plus the 3 multi-turn rows of
`tests/eval_conversations.csv` (reported separately) with the same prompt
and orchestration code, `top_k: 8`, all types, `temperature: 0.0`.

Candidate (`qwen3-embedding:0.6b`, `tests/baselines/m0_e2e_qwen3.json`):
**27/27 PASS, 0 FAIL, 47 OK / 0 INVALID citations**; multi-turn
conversations **3/3 PASS**, 0 INVALID. Conditions recorded in the report:
`qwen2.5:7b`, `temperature: 0.0`, `top_k: 8`, all types, system prompt
sha256 `382e7497...1717c601`, 1,774 docs / 1,811 chunks, 1024 dims,
generation "2".

Baseline (`all-MiniLM-L6-v2`, `tests/baselines/m0_e2e_minilm.json`):
**23/27 PASS, 4 FAIL** (rows 1, 6, 14, 18), 39 OK / 0 INVALID
citations; conversations **1/3 PASS**. The candidate fixes all four baseline
failures and both conversation failures with no new failures; there are no
pre-existing failures left to waive. Python remains the behavioural oracle
until cutover.

## Migration fixtures

- `server/internal/chats/testdata/legacy_chats.db` — synthetic Python
  `chat_store.py` chats.db (two conversations, assistant payload_json, draft
  binding) used by Go compatibility tests.
- `tests/fixtures/db/brew_schema_v3_fixture.db` — synthetic Python
  `personal/db.py` schema v3 brew.db (recipes + child tables, inventory, alias,
  draft with ops_log, hash-only write audit; no real personal data).

## Baseline copies / safety

A local working copy of the baseline runtime data was saved under
`data/m0_workspace/` (`chroma_db/`, `chats.db`, `brew.db`; gitignored via
`data/m0_workspace/`) for baseline comparison. The real runtime files
(`data/chroma_db/`, `data/chats.db`, `data/user_data/brew.db`) were not
overwritten by the Go baseline runs. The live Go smoke test used a temporary
copy of `knowledge.db` and a temporary `chats.db`; the committed fixtures
above are synthetic.
