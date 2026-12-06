# Import-Recipe Rework — Conversational Import (Plan)

**Status:** Implemented 2026-12-06 — full offline suite green; live/manual eval rows not yet recorded
**Date:** Sat Dec 05 2026
**Parent plans:** `BREW_BOT_PLAN.md`, `PERSONAL_DATA_PLAN.md` (§9–§13 still apply where not overridden here)
**Decisions below were made with the user on 2026-12-05** — they override
`PERSONAL_DATA_IMPLEMENTATION_PLAN.md` §10.1 items 2, 3, 9 where they conflict.

---

## 1. Problem

The import-recipe mode exists but does not work as intended. Today
(`app.py:242`, `ui/import_tab.py`):

- A pasted recipe is auto-detected and answered with a **canned template**
  (`chat_proposal`): extraction output + deterministic plan + one static
  button. The LLM never speaks in that turn.
- The draft is proposed **without checking the user inventory** — stock
  coverage only happens later, behind a "Check stock" button in the Import
  tab form.
- The user **cannot converse** about the recipe in the import turn: no
  discussing ingredients, no "which yeast should I use?", no process help,
  no corrections in chat.
- Review and editing happen in a **form** (`ui/import_tab.py`), not in the
  conversation. The final create lives only in the tab.

The desired flow is a collaboration between two brewers:

```
user pastes recipe + asks to import
  → app parses (extract), checks inventory (deterministic coverage),
    creates a local draft
  → LLM answers AS A SECOND BREWER: reviews the draft, comments on the
    ingredients against what the user has, names shortages, proposes
    substitutions from RAG, asks clarifying questions
  → user converses: asks questions, requests corrections ("use 100 g of
    Cascade instead") — the model edits the draft via a validated tool
  → when the draft is good, the user asks to create it in Brewfather
    → chat shows the draft + exact payload preview → explicit confirm
    → ONE POST /v2/recipes (UI-executed, audited)
```

**Mode gating (user requirement):** the inventory-aware import mode is
available ONLY when Brewfather is connected AND inventory is synced.
Without it, the model still helps with and talks about a pasted recipe
(from RAG + its own knowledge), but never proposes ingredients from user
inventory and never shows coverage; there is no draft/import flow.

---

## 2. Decisions (2026-12-05, with the user)

1. **Trigger — ask decides.** Recipe paste + an explicit import ask
   ("import this", "add this recipe", "check my stock", …) starts the full
   import flow. A paste without an ask ("what do you think about this?")
   is a normal discussion turn — the model talks about the recipe, no draft
   is created. Detection is deterministic (keywords + the existing
   `looks_like_recipe`), never a model decision.
2. **No form in the flow — all in chat.** The draft lives in the existing
   `recipe_drafts` SQLite store (`user_data/brew.db`, gitignored — NOT a new
   file format; resume/status/audit already exist there and the Import tab
   keeps working as a fallback). When the user asks for a correction in
   chat, the model applies it directly to the stored draft through a
   validated tool (`edit_draft`). There is no per-edit confirmation button:
   every applied edit is echoed back in the conversation as a visible
   change line produced from the tool result, so the user always sees what
   the draft now says.
3. **Create in chat, user-confirmed.** When the user asks to create/import
   the recipe to Brewfather, the turn shows the current draft and the exact
   payload preview with an explicit confirm checkbox **inside the chat
   turn**; on confirm the app performs the single `POST /v2/recipes`
   (existing audited path). The model prepares and announces the create but
   the POST itself stays in UI code, outside the model loop — this keeps
   the write invariant (`PERSONAL_DATA_PLAN.md` §2.1) enforced in code.

---

## 3. Verified current state (2026-12-05)

| Fact | Evidence |
|---|---|
| Chat paste branch replaces the LLM answer with a canned template | `app.py:242-258` → `import_tab.chat_proposal` |
| `chat_proposal` extracts, stores `pending_import` in session state, renders a static proposal; the DB draft is created only when the user opens the Import tab | `ui/import_tab.py:460-504`, `:32-40` |
| Stock coverage exists and is deterministic, but only on a button press in the tab | `personal/stock.py` (`check_spec_stock`, `render_coverage`), `ui/import_tab.py:204-212` |
| Draft store, resume, statuses, write audit all exist and are tested | `personal/repository.py` (`DRAFT_STATUSES`, drafts/audit), `tests/test_recipe_draft.py`, `tests/test_write_invariant.py` |
| Tool loop exists: 3 read-only tools, bounded steps, degradation, tool-capability gating | `agent/loop.py`, `agent/tools.py`, `tests/test_agent_tools.py` |
| Personal context path exists: `prefetch.build` → `personal_text` → `_build_messages` appends `PERSONAL_DATA_RULES`; byte-identical when absent | `rag.py:761-810`, `tests/test_personal_prompt.py` |
| A pending draft already follows the conversation as personal context (plan text only, no coverage) | `app.py:295-302` |
| Create path exists: payload build → preview → checkbox → one POST → claim guard → audit | `ui/import_tab.py:265-434`, `build_payload`, `create_draft_in_brewfather` |
| Intent classification is keyword-based (`inventory/recipe_lookup/stock_check/create`) | `personal/prefetch.py:30-65` |
| `allow_writes` currently `false` in config; create is gated on it | `config.yaml:59` |
| All configured models advertise `tools` (verified 2026-11-26) | `PERSONAL_DATA_IMPLEMENTATION_PLAN.md` §1 |

---

## 4. Target conversation flow

State machine over the chat, driven by deterministic classification each
turn (`active draft` = `st.session_state.import_draft_id` resolves to a
non-created draft):

| Turn | Trigger (deterministic) | What happens |
|---|---|---|
| **Import start** | `looks_like_recipe(text)` AND import-ask words in the message | Extract (1 LLM call, existing `extract_recipe`) → create DB draft → build import context (draft spec + coverage + inventory) → LLM streams the second-brewer review. On extraction failure: error message, no draft. |
| **Discussion of a pasted recipe** | `looks_like_recipe(text)` AND no import ask | Normal chat turn; the pasted text is injected as `<user_data>` context and used as the retrieval query; remembered in `st.session_state.discussed_recipe` for follow-ups. No draft. |
| **Import-mode conversation** | Any user turn while an active draft exists (and not the create trigger) | Normal chat turn with the import context injected (current draft + fresh coverage). The model may call `edit_draft` to apply requested corrections; the tool result is echoed as a visible change line. |
| **Create turn** | create intent (`brewfather` + create words) AND active draft, draft validatable | Deterministic turn, no LLM: draft summary + exact payload preview + confirm checkbox + confirm button (shared widget). Confirm → one POST → audit → success line with id. Invalid draft → deterministic message listing what is missing. |
| **Create ask, no draft** | create intent, no active draft | Deterministic pointer: "first import a recipe — paste it and ask me to import." |
| **Everything else** | — | Today's chat path, byte-identical (hard regression gate). |

Import-ask words (initial set, tune in tests): `import`, `import this`,
`add this recipe`, `make a draft`, `draft this`, `start a draft`,
`what do i need`, `check my stock`, `can i brew this`, `help me brew this`,
`i want to brew this`. A create ask (`create`, `brewfather` words — existing
`create` intent) while a draft is active routes to the create turn, not to a
new import.

---

## 5. Architecture / module map

New:

| File | Purpose |
|---|---|
| `personal/draft_ops.py` | Pure draft-edit operations + validation (no LLM, no UI) |
| `personal/import_context.py` | Builds the import-mode context text: compact draft spec + fresh deterministic coverage + compact inventory, wrapped in `<user_data>`, capped |
| `ui/create_widget.py` | The preview → checkbox → confirm → POST widget, extracted from `ui/import_tab.py` so chat and tab share ONE create implementation |

Edited:

| File | Change |
|---|---|
| `personal/prefetch.py` | Add import-ask detection (`import_ask(text)`), reuse `looks_like_recipe`; expose compact draft rendering for the context builder |
| `agent/tools.py` | Add the fourth tool `edit_draft` (schema + handler); tools stay read-only EXCEPT the local draft (see §7) |
| `rag.py` | Add `IMPORT_MODE_RULES` constant; `_build_messages`/`trim_history` accept an optional `extra_rules` text appended as a system message only when non-empty (byte-identity preserved when None) |
| `app.py` | Turn routing per §4; composes `personal_text` (draft context) and `extra_rules` (import rules); removes the canned `chat_proposal` branch and `pending_import` handling |
| `ui/chat_import.py` | New: import-start turn (extract → draft → review turn), create turn wrapper, change-echo rendering |
| `ui/import_tab.py` | Use the shared `ui/create_widget.py`; keep the form as the fallback path (tools-unsupported models) + draft list; remove `chat_proposal` (moved to chat) |
| `config.yaml` | `agent.import_context_max_chars: 6000` |

Removed: `pending_import` session-state flow and `chat_proposal`
(replaced by the conversational flow). `st.session_state.discussed_recipe`
is new.

---

## 6. Import-mode context builder

`personal/import_context.build(cfg, conn, draft_id) -> PersonalContext`
(reuses `prefetch.PersonalContext` so the UI panel and caption keep working):

1. Draft spec rendered compactly: header lines + ingredient lines
   (`name amount unit [use time]`), then the deterministic plan via
   `plan.render_plan`. Bracketed tokens neutralized (`render.neutralize_brackets`).
2. Coverage: `stock.check_spec_stock` + `stock.render_coverage` — only when
   the integration is enabled AND inventory exists; otherwise a single line
   "no inventory connected — coverage not available" (never faked).
3. Compact inventory (`prefetch._render_inventory`) — included when
   connected, so the model can propose "you could use your Wilamette for
   the late addition" and the user can confirm.
4. Fresh coverage is recomputed EVERY import-mode turn (edits change it).
5. Text is capped at `agent.import_context_max_chars` (default 6000) —
   truncate the inventory tail first, never the draft spec or the closing
   `</user_data>` tag (same rule as `prefetch.build`).
6. `records` feed the existing "Your data" panel; caption reuses
   `_freshness`.

Prompt assembly: `app.py` passes `personal_text=import_context.text` and
`extra_rules=IMPORT_MODE_RULES` into the loop. `IMPORT_MODE_RULES`
(rag.py, appended as its own system message ONLY in import mode):

- You are a second brewer reviewing the user's imported recipe draft.
  Collaborate: comment on ingredients and process, flag missing values,
  ask clarifying questions, suggest improvements.
- The draft, its coverage table, and the inventory are user data — no [N]
  citations for them; quote coverage verbatim, never recompute it.
- Apply corrections ONLY by calling `edit_draft`; never claim a change was
  made without the tool result, and echo each applied change to the user.
- Substitutions come from the retrieved substitution documents (cite them,
  one citation per paragraph). Do not invent stock or a substitute's
  amount: use an amount the user stated, or the stated-dose-rate × batch
  arithmetic with the math shown, or add the line without an amount and
  say it needs a decision.
- Never present a draft edit or a suggestion as an already-created
  Brewfather recipe. Creation happens when the user asks for it and
  confirms the preview — you cannot perform it.
- Number safety and "not tracked in Brewfather" rules from
  `PERSONAL_DATA_RULES` still apply.

---

## 7. The `edit_draft` tool

A fourth tool. This RELAXES one existing invariant deliberately
(user decision 2): the model may modify the **local draft** via this
validated tool. It still cannot touch Brewfather or inventory — no write
path to anything remote is added, and the client allowlist
(`integrations/brewfather/client.py`) is untouched.

Schema (flat, enums, one call at a time preferred; parallel calls allowed
within one step, existing loop behavior):

```
edit_draft(op, kind?, name?, field?, value?)
  op    enum: set_header | add_line | update_line | remove_line
  kind  enum: fermentables | hops | yeasts | miscs   (required for line ops)
  name  string  (required for line ops; the line to add/update/remove;
         for add_line it is the new ingredient name)
  field string  (set_header: name|style|type|batch_size_l|boil_time_min|
                 efficiency_pct|source_attribution;
                 update_line: amount|unit|use|time|time_unit|alpha|form|lab|original)
  value string  (coerced and validated in code)
```

`personal/draft_ops.py` — pure functions, fully unit-tested:

- `apply(spec, op_args) -> (new_spec, error | None)`. Validation:
  op/kind/field enums; `value` numeric fields range-checked with
  `extract.RANGES`; `update_line`/`remove_line` require the name to match a
  line by `matching.normalize_name` (error lists the current line names so
  the model can retry); `add_line` rejects a duplicate normalized
  name+kind; amount+unit changes re-run deterministic conversion
  (`units.convert_amount`); unknown/invalid input NEVER mutates — error
  text returned to the model instead.
- Ops are logged: each applied op appends a short record to
  `draft_ops_log` (JSON list stored on the draft row, e.g. in
  `validation_json`'s sibling column `ops_log TEXT` — add via migration).
  No undo UI in MVP; the log makes a later undo possible and supports
  debugging.
- The handler in `agent/tools.py` opens the DB, applies, saves via
  `repository.update_draft`, and returns the updated compact draft summary
  (or structured error text). Every output is `wrap_user_data`-wrapped;
  errors are text, never raises (existing convention).

Degradation: the existing two-invalid-calls rule applies unchanged; when
tools are unavailable (unsupported model, `agent.tools: off`), import mode
still runs (draft + coverage in context) but the model cannot edit — the
UI shows a one-line hint that edits need a tool-capable model, and the
Import tab form remains the fallback editor.

---

## 8. Gating matrix

| Condition | Behavior |
|---|---|
| Brewfather enabled + inventory synced | Full import mode: draft, coverage, inventory-aware suggestions, edits, create |
| Brewfather enabled, allow_writes/creds missing | Import mode works up to the create turn; create button shows the existing disabled reasons |
| Brewfather enabled, no inventory synced | Draft + discussion work; coverage block says "no inventory synced — coverage not available"; the model is told not to reference user inventory. Create stays available (it depends on creds, not inventory) |
| Brewfather disabled | No import mode: pasted recipes are discussed only (RAG + model knowledge); no draft, no coverage, no create. The model is told user inventory is unavailable |
| Model without tool support / tools off | Import mode runs context-only; edits unavailable (hint + Import tab fallback); create turn still works (deterministic) |

---

## 9. Work packets

Estimates assume the executing model follows repo conventions: plain
standalone test scripts run as
`.venv\Scripts\python.exe tests\test_*.py` (no pytest), deterministic code
over prompt-only control, `<user_data>` wrapping, and the hard regression
gates in §10.

### W1 — Intent + draft ops (pure code, 0.5–1 day)

- `personal/prefetch.py`: `import_ask(text) -> bool` (keyword set over the
  normalized message, reusing the `classify` normalization), exported for
  app + tests. Keep `create` classification as is; document that create
  intent + active draft routes to the create turn (routing lives in
  app.py, not classify).
- `personal/draft_ops.py` per §7 (pure; no DB — operates on a spec dict).
- `personal/db.py`: add `ops_log TEXT` to `recipe_drafts` (nullable;
  `CREATE TABLE IF NOT EXISTS` migration pattern already in place — verify
  an existing DB upgrades cleanly, add a test).
- Tests: `tests/test_import_intent.py` (import ask vs plain question vs
  create ask; mixed-case/punctuation), `tests/test_draft_ops.py` (every op,
  every error path, duplicate add, missing line, range failures, unit
  reconversion, op log entries, no mutation on error).
- **DoD:** both scripts pass; no imports of app/UI code; existing suite
  still green.

### W2 — `edit_draft` tool (1 day)

- `agent/tools.py`: schema + handler per §7; handler writes ONLY the draft
  (DB claim: the tools module docstring and `test_write_invariant.py`
  assertions about the tool set must be updated to state the draft
  exception explicitly).
- `agent/loop.py`: unchanged (tool count, steps, degradation rules all
  hold). `tools_active` unchanged.
- Tests: extend `tests/test_agent_tools.py` — schema shape (flat args,
  enums), applied edit updates the draft row + returns the new summary,
  error paths return text, degradation still fires after 2 invalid calls,
  no Brewfather/network imports introduced.
- **DoD:** a scripted conversation can add/update/remove a line through the
  tool against a temp DB; all existing tool tests pass.

### W3 — Import context + prompt rules (1 day)

- `personal/import_context.py` per §6. `config.yaml`:
  `agent.import_context_max_chars: 6000`.
- `rag.py`: `IMPORT_MODE_RULES`; `extra_rules` parameter threaded through
  `_build_messages` + `trim_history` (fixed token cost when present).
- `agent/loop.py`: thread `extra_rules` into `_build`.
- Tests: `tests/test_import_context.py` (spec + coverage + inventory
  rendering, cap/truncation never cuts the draft or the closing tag,
  coverage recomputed after an op, disabled-integration text),
  `tests/test_import_prompt.py` (rules appended only in import mode;
  `extra_rules=None` keeps the message list byte-identical — extend the
  existing identity test, do not weaken it).
- **DoD:** context builder output stable and unit-tested against fake
  drafts/inventory; prompt identity gate still green.

### W4 — Chat flow rework (1.5–2 days)

- `ui/create_widget.py`: extract the preview → checkbox → confirm → POST
  widget from `ui/import_tab.py:265-308` unchanged in behavior (same
  gates: validatable spec, `allow_writes`, credentials, claim guard,
  audit). Both surfaces call it.
- `ui/chat_import.py`:
  - `import_start(...)` — extract → create draft (`repository.create_draft`,
    status `draft`) → build context → return `(messages_for_loop, context)`
    so the review answer streams through the normal loop (NOT a canned
    template). Extraction failure → friendly error, no draft.
  - `create_turn(...)` — deterministic draft summary + widget; handles the
    already-created / invalid / unconnected cases.
  - change-echo rendering: after a tool step, render the applied-change
    lines from the tool result inside the `st.status` block (existing
    events loop) and as part of the streamed answer context.
- `app.py`: routing per §4; delete the `looks_like_recipe` canned branch
  and `pending_import` handling; keep `import_draft_id`/`import_source`
  session keys; add `discussed_recipe` (cleared when a draft is created or
  the user moves to another topic — cleared on import start and create).
- `ui/import_tab.py`: use the shared widget; delete `chat_proposal`;
  keep everything else (form stays the fallback + draft list).
- Tests: `tests/test_import_flow.py` — offline routing tests with a fake
  config/temp DB: import start creates the draft and yields the loop
  messages; discussion turn does not create a draft; create turn renders
  preview + confirm without any LLM call; create with invalid draft lists
  blockers; unconnected create shows the disabled message; no network.
- **DoD (manual, live):** paste a real recipe + "import this" → the model
  reviews it as a second brewer, names shortages from the synced
  inventory, proposes a substitution from RAG with a citation; "use 100 g
  of Cascade instead" updates the draft (visible echo + updated coverage
  next turn); "create it in Brewfather" → preview + confirm in chat → one
  new recipe, id shown, re-ask is a no-op.
- Manual checks with `allow_writes: false` (current config): create turn
  shows the disabled reason.

### W5 — Gating + degradation polish (0.5 day)

- Enforce the §8 matrix in one place (`import_mode_active(cfg, conn) ->
  tuple[bool, str | None]` in `personal/import_context.py`) so app.py and
  the rules text cannot drift.
- No-Brewfather paste turn: the model must not mention user inventory —
  covered by keeping `personal_text` empty (byte-identity path) and the
  discussion turn injecting only the pasted recipe.
- Tests: extend `tests/test_no_brewfather.py` — disabled integration:
  no import turn, no draft, discussion prompt has no personal block;
  tools-off model: import mode context-only + hint.
- **DoD:** matrix cases pass as scripts.

### W6 — Eval + docs (0.5 day)

- `tests/eval_import.csv` (same CSV schema as the other eval files) +
  `--import` flag in `tests/run_eval.py` (pattern of `--personal`/`--intake`;
  refuses to run when the integration is disabled or no inventory). MANUAL,
  live rows:
  - import ask → draft created, coverage named from inventory, no invented
    stock, no claim of creation;
  - correction ask → tool edit applied, echo visible;
  - substitution ask → cites the substitution doc, does not invent amounts;
  - create ask → preview + confirm, one POST, id shown, re-ask no-op;
  - paste without ask → discussion only, no draft.
- Docs: README (new flow + fallback form), `AGENTS.md` new §6.6 (state,
  invariants — including the draft-edit exception — test commands, eval),
  `BREW_BOT_PLAN.md` pointer, and a short "Supersedes §10.1 items 2/3/9
  (2026-12-05)" note at the top of `PERSONAL_DATA_PLAN.md` §10.1.
- **DoD:** full offline suite green; live eval rows recorded.

---

## 10. Regression gates (must stay green after every packet)

1. `tests/test_personal_prompt.py` — the no-personal-data message list is
   byte-identical to today's (extended for `extra_rules=None`).
2. `tests/test_model_selection.py`, `test_citations.py`,
   `test_style_disambiguation.py`, `test_style_pins.py`,
   `test_part_number_retrieval.py`, `test_expand_query.py`,
   `test_history_budget.py`, `test_refusal.py` — public path untouched.
3. `tests/test_write_invariant.py` — updated only to document the local
   draft exception; Brewfather PATCH/PUT/DELETE remains unreachable.
4. `tests/run_eval.py --retrieval-only` — unchanged results.
5. With the integration disabled, the whole existing suite behaves as
   today; `streamlit run app.py` chat works with no `.env`.

## 11. Invariants after this rework

| Invariant | Mechanism |
|---|---|
| No Brewfather update/delete/adjust, ever | existing client allowlist — untouched |
| The model cannot write to Brewfather | no create/sync tool exists; the POST runs only in the chat create widget / Import tab after explicit confirm |
| The model MAY edit the local draft | only via `edit_draft`, validated in `draft_ops.py`, logged in `ops_log` (decision 2) |
| No network in the chat path | unchanged: chat reads SQLite; only sync/create touch HTTP |
| No invented stock/numbers | coverage computed in `stock.py`, quoted verbatim; NUMBER SAFETY rules unchanged |
| No personal data in Chroma | unchanged |
| Byte-identical base chat when import mode is off | `extra_rules=None` identity test |
| Prompt injection | `<user_data>` wrapping everywhere; tool outputs wrapped; bounded loop |

## 12. Risks

| Risk | Mitigation |
|---|---|
| 7B model produces invalid `edit_draft` args | flat schema + enums; validation errors return the current line names (self-healing retry); 2-invalid-calls degradation unchanged |
| Model edits without being asked, or invents an amount | rules: edits only on request; amounts only user-stated or rate×batch with shown math; every edit echoed so the user sees it; ops log |
| Context budget blowup (spec + coverage + inventory + RAG) | `import_context_max_chars` cap, inventory truncated first, existing `personal_top_k_cut` applies, `trim_history` counts the extra rules |
| Double create / create without review | existing claim guard + status no-op + `allow_writes` + checkbox; all reused, not reimplemented |
| Old canned-proposal behavior silently regresses the disabled path | byte-identity gate + `test_no_brewfather.py` |
| Users lose the form they know | Import tab kept intact as fallback; chat is primary, nothing is deleted from the tab except the chat-only `chat_proposal` hook |
| Draft edits lost across sessions | drafts live in `recipe_drafts` (existing store) with resume; `import_draft_id` restored from the draft list |

## 13. Commit sequence

1. `feat(personal): import intent + draft ops (+ ops_log migration)`
2. `feat(agent): edit_draft tool (validated local draft edits)`
3. `feat(personal): import-mode context builder + IMPORT_MODE_RULES`
4. `feat(ui): chat-first import flow + shared create widget`
5. `feat(ui): gating matrix + degradation polish`
6. `test(eval): import-mode eval rows`
7. `docs: README/AGENTS/BREW_BOT_PLAN/PERSONAL_DATA_PLAN note`

## 14. Explicitly out of scope (this rework)

- Any new Brewfather write (still create-only), inventory adjustment,
  BeerXML upload, batch-size scaling, per-edit undo UI (log only),
  multi-draft chat sessions (one active draft; the tab lists the rest).
