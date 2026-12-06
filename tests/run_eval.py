"""Eval runner: asks every question in eval_questions.csv, scores answers.

Keyword syntax (expected_keywords column):
- groups separated by ';': every group must match (AND)
- alternatives inside a group separated by '|': any one matches (OR)
- matching is case-insensitive substring
- "MANUAL": skipped by the runner; human fills pass_fail after review

Run:
    .venv\\Scripts\\python.exe tests\\run_eval.py
    .venv\\Scripts\\python.exe tests\\run_eval.py --retrieval-only  # no LLM
    .venv\\Scripts\\python.exe tests\\run_eval.py --personal  # Brewfather rows (needs a synced local DB)
    .venv\\Scripts\\python.exe tests\\run_eval.py --intake    # text-intake rows (no Brewfather needed)
    .venv\\Scripts\\python.exe tests\\run_eval.py --import     # conversational import (enabled + inventory)

The opt-in files (eval_personal.csv / eval_intake.csv / eval_import.csv) use the same columns
and writer as eval_questions.csv; the normal run is untouched by them.

Numbered citations [N] refer to the Nth retrieved document (format_context
numbers the prompt's context blocks 1..k in retrieval order, and the UI's
sources panel shows the same order). The citation audit is console-only and
non-gating: every [N] in an answer is checked against the number of
documents retrieved for that turn. Verdicts: OK (in 1..k range), INVALID
(out of range — the model invented a citation). The audit also reports how
many of the retrieved documents were never cited (coverage). PASS/FAIL
scoring is unchanged.
"""
import argparse
import csv
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from rag import ask, get_retrieved_sources  # noqa: E402

CSV_PATH = ROOT / "tests" / "eval_questions.csv"
PERSONAL_CSV_PATH = ROOT / "tests" / "eval_personal.csv"
INTAKE_CSV_PATH = ROOT / "tests" / "eval_intake.csv"
IMPORT_CSV_PATH = ROOT / "tests" / "eval_import.csv"
CONVERSATION_PATH = ROOT / "tests" / "eval_conversations.csv"
EXCERPT_LEN = 350
EVAL_FIELDS = ["question", "expected_keywords", "actual_excerpt", "pass_fail", "notes"]

# One marker may list several documents, e.g. "[2]" or "[1, 2]"; a marker
# never contains "[source: ...]" text, so bracketed words are ignored.
CITATION_RE = re.compile(r"\[(\d+(?:\s*,\s*\d+)*)\]")
ADJACENT_CITATION_RE = re.compile(r"\[(\d+(?:\s*,\s*\d+)*)\]\s+\[(\d+(?:\s*,\s*\d+)*)\]")
SENTENCE_RE = re.compile(r"[^.!?]+[.!?]+")


def score(answer: str, expected: str) -> str | None:
    """Return 'PASS'/'FAIL', or None for MANUAL rows."""
    expected = expected.strip()
    if not expected or expected.upper() == "MANUAL":
        return None
    text = answer.lower()
    for group in expected.split(";"):
        alternatives = [a.strip().lower() for a in group.split("|") if a.strip()]
        if alternatives and not any(a in text for a in alternatives):
            return "FAIL"
    return "PASS"


def cited_numbers(answer: str) -> list[int]:
    """Cited document numbers in order of first appearance (no duplicates)."""
    numbers = []
    for match in CITATION_RE.finditer(answer):
        for part in match.group(1).split(","):
            n = int(part)
            if n not in numbers:
                numbers.append(n)
    return numbers


def audit_citations(answer: str, sources: list[dict]) -> list[tuple[int, str]]:
    """[(number, verdict)] for each cited number.

    verdict is 'OK' (1..k of this turn's retrieved docs) or 'INVALID'
    (out of range — an invented citation).
    """
    k = len(sources)
    return [(n, "OK" if 1 <= n <= k else "INVALID") for n in cited_numbers(answer)]


def sentence_count(answer: str) -> int:
    """Rough sentence count for citation-density denominator."""
    return max(1, len(SENTENCE_RE.findall(answer)))


def citation_density(answer: str) -> float:
    """Citation markers per sentence."""
    return len(CITATION_RE.findall(answer)) / sentence_count(answer)


def duplicate_citation_count(answer: str) -> int:
    """Citations that repeat a number already seen in the same paragraph."""
    duplicates = 0
    for para in answer.split("\n\n"):
        seen = set()
        for match in CITATION_RE.finditer(para):
            for part in match.group(1).split(","):
                n = int(part.strip())
                if n in seen:
                    duplicates += 1
                else:
                    seen.add(n)
    return duplicates


def adjacent_citation_count(answer: str) -> int:
    """Count of adjacent citation markers like '[1] [2]'."""
    return len(ADJACENT_CITATION_RE.findall(answer))


def run_conversation(turns: list[dict]) -> tuple[str, list[dict]]:
    """Run a multi-turn conversation, returning the last answer + its sources.

    Each turn is scored independently using its own ``expected`` keywords; the
    conversation history is accumulated so context-loss bugs can be detected.
    """
    history: list[tuple[str, str]] = []
    last_answer = ""
    last_sources: list[dict] = []
    for turn in turns:
        question = turn["question"]
        last_answer, last_sources = ask(question, history=history)
        history.append(("user", question))
        history.append(("assistant", last_answer))
    return last_answer, last_sources


def _run_single_turn(rows: list[dict], results: list, citation_totals: dict) -> None:
    for i, row in enumerate(rows, 1):
        q = row["question"]
        print(f"[{i}/{len(rows)}] {q}")
        answer, sources = ask(q)
        row["actual_excerpt"] = " ".join(answer.split())[:EXCERPT_LEN]
        verdict = score(answer, row["expected_keywords"])
        row["pass_fail"] = verdict if verdict else "MANUAL"
        results.append(verdict)
        print(f"    -> {row['pass_fail']}: {row['actual_excerpt'][:120]}...")

        findings = audit_citations(answer, sources)
        row_counts = dict.fromkeys(citation_totals, 0)
        for _, citation_verdict in findings:
            citation_totals[citation_verdict] += 1
            row_counts[citation_verdict] += 1
        printed = (
            "    citations: {OK} ok, {INVALID} invalid".format(**row_counts)
        )
        if sources:
            printed += f"; cited {len(findings)}/{len(sources)} retrieved docs"
        print(printed)
        for n, citation_verdict in findings:
            if citation_verdict != "OK":
                print(f"      INVALID: [{n}] (retrieved docs are 1..{len(sources)})")


def _run_multi_turn(rows: list[dict], results: list, citation_totals: dict) -> None:
    for i, row in enumerate(rows, 1):
        turns = json.loads(row["turns"])
        print(f"[conv {i}/{len(rows)}] {turns[0]['question']}")
        answer, sources = run_conversation(turns)
        row["actual_excerpt"] = " ".join(answer.split())[:EXCERPT_LEN]
        verdict = score(answer, row["expected_keywords"])
        row["pass_fail"] = verdict if verdict else "MANUAL"
        results.append(verdict)
        print(f"    -> {row['pass_fail']}: {row['actual_excerpt'][:120]}...")

        findings = audit_citations(answer, sources)
        row_counts = dict.fromkeys(citation_totals, 0)
        for _, citation_verdict in findings:
            citation_totals[citation_verdict] += 1
            row_counts[citation_verdict] += 1
        printed = (
            "    citations: {OK} ok, {INVALID} invalid".format(**row_counts)
        )
        if sources:
            printed += f"; cited {len(findings)}/{len(sources)} retrieved docs"
        print(printed)


def _run_intake(rows: list[dict], results: list) -> None:
    """Text-intake rows: extract + deterministic plan (no Brewfather).

    The 'question' cell holds the pasted recipe text; the scored answer is
    the proposed plan plus the missing/not-stated list (plan §15.2).
    """
    from config import load_config
    from personal import extract
    from personal.extract import ExtractError
    from personal.plan import render_plan

    cfg = load_config()
    for i, row in enumerate(rows, 1):
        print(f"[intake {i}/{len(rows)}] {row['question'][:60]}...")
        try:
            spec = extract.extract_recipe(row["question"], cfg=cfg)
            answer = (
                render_plan(spec)
                + "\n\nmissing/not stated: "
                + ("; ".join(spec["missing_fields"]) or "none")
            )
        except ExtractError as exc:
            answer = f"EXTRACTION FAILED: {exc}"
        row["actual_excerpt"] = " ".join(answer.split())[:EXCERPT_LEN]
        verdict = score(answer, row["expected_keywords"])
        row["pass_fail"] = verdict if verdict else "MANUAL"
        results.append(verdict)
        print(f"    -> {row['pass_fail']}: {row['actual_excerpt'][:120]}...")


def _run_personal(rows: list[dict], results: list) -> None:
    """Brewfather rows: chat questions answered from the synced local DB.

    Personal context is prefetched exactly like the chat path does
    (prefetch.build) and passed into ask(); no sync is triggered and the
    network is never touched.
    """
    from personal import prefetch

    for i, row in enumerate(rows, 1):
        q = row["question"]
        print(f"[{i}/{len(rows)}] {q}")
        context = prefetch.build(q)
        if context is None:
            row["actual_excerpt"] = "SKIPPED: no personal context prefetched"
            row["pass_fail"] = "FAIL"
            results.append("FAIL")
            print("    -> FAIL: prefetch produced no personal context")
            continue
        answer, _sources = ask(q, personal_text=context.text)
        row["actual_excerpt"] = " ".join(answer.split())[:EXCERPT_LEN]
        verdict = score(answer, row["expected_keywords"])
        row["pass_fail"] = verdict if verdict else "MANUAL"
        results.append(verdict)
        print(f"    -> {row['pass_fail']}: {row['actual_excerpt'][:120]}...")
        print(f"    caption: {context.caption}")


def _import_answer(question, history, cfg, *, draft_id=None, recipe_source=None):
    """One live review/edit/discussion turn through the real local loop."""
    import rag
    from agent import loop
    from personal import db, import_context, render
    from ui import chat_import

    personal_ctx = None
    if draft_id is not None:
        with db.connect(cfg.get("user_db")) as conn:
            personal_ctx = import_context.build(cfg, conn, draft_id)
    personal_text = personal_ctx.text if personal_ctx else None
    recipe_text = render.wrap_user_data(recipe_source) if recipe_source else None
    extra_rules = (
        rag.IMPORT_MODE_RULES if personal_ctx
        else chat_import.RECIPE_DISCUSSION_RULES if recipe_source
        else None
    )
    k = int(cfg.get("top_k", 8))
    if personal_ctx:
        k = min(k, int((cfg.get("agent") or {}).get("personal_top_k_cut", 4)))
    docs = rag.retrieve(rag.expand_query(question, history), k=k)
    result = loop.run(
        question, history, docs, cfg["model"], None, personal_text,
        cfg=cfg, draft_id=draft_id, extra_rules=extra_rules,
        recipe_text=recipe_text,
    )
    response = rag.get_llm(cfg["model"], None).invoke(result.messages)
    answer = response.content
    if isinstance(answer, list):
        answer = "".join(
            part.get("text", "") if isinstance(part, dict) else str(part)
            for part in answer
        )
    answer = rag.normalize_citations(answer)
    if not answer.strip():
        answer = rag.REFUSAL_PHRASE.capitalize() + "."
    if result.changes:
        answer = "Applied draft changes:\n" + "\n".join(
            f"- {change}" for change in result.changes
        ) + "\n\n" + answer
    return answer, rag.docs_to_sources(docs)


def _run_import(rows: list[dict], results: list, citation_totals: dict) -> None:
    """Stateful live import eval; CREATE/REASK never invoke a provider/POST."""
    from config import load_config
    from personal import db, import_context, repository
    from ui import chat_import

    cfg = load_config()
    active_draft_id = None
    history: list[tuple[str, str]] = []
    for i, row in enumerate(rows, 1):
        action, separator, question = row["question"].partition(":")
        action = action.strip().upper()
        question = question.strip() if separator else row["question"].strip()
        print(f"[import {i}/{len(rows)}] {action}: {question[:70]}")
        sources = []
        try:
            if action == "IMPORT":
                active_draft_id, _ = chat_import.import_start(
                    question, cfg, model=cfg["model"],
                )
                with db.connect(cfg.get("user_db")) as conn:
                    draft_row = repository.get_draft(conn, active_draft_id)
                answer, sources = _import_answer(
                    chat_import.IMPORT_REVIEW_REQUEST,
                    history, cfg, draft_id=active_draft_id,
                )
                # Same deterministic opener the UI shows above the review.
                answer = import_context.draft_reply_prefix(
                    json.loads(draft_row["spec_json"]) if draft_row else {}
                ) + "\n\n" + answer
            elif action in ("EDIT", "ASK"):
                if active_draft_id is None:
                    raise RuntimeError("no active draft; run the IMPORT row first")
                answer, sources = _import_answer(
                    question, history, cfg, draft_id=active_draft_id,
                )
            elif action == "DISCUSS":
                with db.connect() as conn:
                    before = conn.execute("SELECT COUNT(*) FROM recipe_drafts").fetchone()[0]
                answer, sources = _import_answer(
                    chat_import.compact_recipe_request(question),
                    history, cfg, recipe_source=question,
                )
                with db.connect() as conn:
                    after = conn.execute("SELECT COUNT(*) FROM recipe_drafts").fetchone()[0]
                answer += f"\n\nDraft rows unchanged: {before} -> {after}."
            elif action in ("CREATE", "REASK"):
                # Deliberately no Streamlit confirm and no provider call. A
                # human performs this row in the UI, including re-ask no-op.
                prepared = chat_import.prepare_create(cfg, active_draft_id)
                answer = prepared.message + (
                    "\n\nMANUAL UI CHECK ONLY: this eval did not confirm and "
                    "did not attempt a Brewfather POST. Review/confirm in "
                    "Streamlit; for REASK verify the id/no-op after creation."
                )
                if prepared.preview:
                    answer += "\nExact preview:\n" + json.dumps(
                        prepared.preview["payload"], ensure_ascii=False,
                    )
            else:
                raise ValueError(f"unknown import eval action {action!r}")
            verdict = score(answer, row["expected_keywords"])
        except Exception as exc:  # live setup/model failures must be visible
            answer = f"ERROR: {type(exc).__name__}: {exc}"
            verdict = "FAIL"
        row["actual_excerpt"] = " ".join(answer.split())[:EXCERPT_LEN]
        row["pass_fail"] = verdict if verdict else "MANUAL"
        results.append(verdict)
        print(f"    -> {row['pass_fail']}: {row['actual_excerpt'][:120]}...")
        findings = audit_citations(answer, sources)
        for _, citation_verdict in findings:
            citation_totals[citation_verdict] += 1
        history.extend([("user", question), ("assistant", answer)])


def _require_import_ready() -> None:
    """--import needs enabled Brewfather and actual synced inventory rows."""
    from config import brewfather_settings, load_config
    from personal import db

    if not brewfather_settings(load_config())["enabled"]:
        print("--import requires integrations.brewfather.enabled: true in config.yaml")
        raise SystemExit(2)
    try:
        with db.connect() as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM inventory_items WHERE deleted_at IS NULL"
            ).fetchone()[0]
    except FileNotFoundError:
        count = 0
    if not count:
        print("--import requires synced inventory: run the sidebar 'Sync now' or "
              "python -m integrations.brewfather.sync_cli first")
        raise SystemExit(2)


def _require_personal_ready() -> None:
    """The --personal flag exits with a clear message when unusable."""
    from config import brewfather_settings, load_config
    from personal import db

    settings = brewfather_settings(load_config())
    if not settings["enabled"]:
        print("--personal requires integrations.brewfather.enabled: true in config.yaml")
        raise SystemExit(2)
    try:
        with db.connect() as conn:
            rows = conn.execute(
                "SELECT (SELECT COUNT(*) FROM recipes WHERE deleted_at IS NULL)"
                " + (SELECT COUNT(*) FROM inventory_items WHERE deleted_at IS NULL)"
            ).fetchone()[0]
    except FileNotFoundError:
        rows = 0
    if not rows:
        print("--personal requires synced data: run the sidebar 'Sync now' or "
              "python -m integrations.brewfather.sync_cli first")
        raise SystemExit(2)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the brewing eval questions.")
    parser.add_argument(
        "--retrieval-only",
        action="store_true",
        help="print top-k (type, source) per question without calling the LLM",
    )
    parser.add_argument(
        "--personal", action="store_true",
        help="run eval_personal.csv (Brewfather must be enabled and synced)",
    )
    parser.add_argument(
        "--intake", action="store_true",
        help="run eval_intake.csv (text intake; no Brewfather needed)",
    )
    parser.add_argument(
        "--import", dest="import_mode", action="store_true",
        help="run eval_import.csv (Brewfather enabled + synced inventory required)",
    )
    args = parser.parse_args()
    if sum(bool(value) for value in (args.personal, args.intake, args.import_mode)) > 1:
        parser.error("--personal, --intake, and --import are mutually exclusive")

    csv_path = CSV_PATH
    if args.personal:
        csv_path = PERSONAL_CSV_PATH
        _require_personal_ready()
    elif args.intake:
        csv_path = INTAKE_CSV_PATH
    elif args.import_mode:
        csv_path = IMPORT_CSV_PATH
        _require_import_ready()

    with open(csv_path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    conversation_rows = []
    if (not args.personal and not args.intake and not args.import_mode
            and CONVERSATION_PATH.exists()):
        with open(CONVERSATION_PATH, newline="", encoding="utf-8") as f:
            conversation_rows = list(csv.DictReader(f))

    if args.retrieval_only:
        for i, row in enumerate(rows, 1):
            print(f"[{i}/{len(rows)}] {row['question']}")
            for rank, src in enumerate(get_retrieved_sources(row["question"]), 1):
                print(f"    {rank}. ({src['type']}) {src['source']}")
        return

    results: list = []
    citation_totals = {"OK": 0, "INVALID": 0}
    if args.intake:
        _run_intake(rows, results)
    elif args.personal:
        _run_personal(rows, results)
    elif args.import_mode:
        _run_import(rows, results, citation_totals)
    else:
        _run_single_turn(rows, results, citation_totals)
        _run_multi_turn(conversation_rows, results, citation_totals)

    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=EVAL_FIELDS)
        writer.writeheader()
        writer.writerows(rows)

    if conversation_rows:
        with open(CONVERSATION_PATH, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(
                f,
                fieldnames=["turns", "expected_keywords", "actual_excerpt", "pass_fail", "notes"],
            )
            writer.writeheader()
            writer.writerows(conversation_rows)

    passed = results.count("PASS")
    failed = results.count("FAIL")
    manual = results.count(None)
    print("-" * 60)
    print(f"TOTAL: {passed} pass, {failed} fail, {manual} manual review")
    print("citations: {OK} ok, {INVALID} invalid".format(**citation_totals))

    # Citation-density summary across all evaluated answers.
    all_answers = [r["actual_excerpt"] for r in rows + conversation_rows]
    total_sentences = sum(sentence_count(a) for a in all_answers)
    total_markers = sum(len(CITATION_RE.findall(a)) for a in all_answers)
    avg_density = total_markers / max(1, total_sentences)
    spammy_paragraphs = sum(duplicate_citation_count(a) + adjacent_citation_count(a) for a in all_answers)
    print(f"citation density: avg {avg_density:.1f} per sentence, {spammy_paragraphs} spammy paragraphs")

    if failed:
        print("FAILING QUESTIONS:")
        for row in rows:
            if row["pass_fail"] == "FAIL":
                print(f"  - {row['question']}")
        for row in conversation_rows:
            if row["pass_fail"] == "FAIL":
                turns = json.loads(row["turns"])
                print(f"  - [conversation] {turns[0]['question']}")


if __name__ == "__main__":
    main()
