"""M0 retrieval acceptance gate harness (deterministic, LLM-free).

Evaluates the hand-verified golden set in tests/retrieval_golden.json against
retrieval reports from three independent backends:

  minilm   Python reference index: ChromaDB + all-MiniLM-L6-v2 (pure
           embedding similarity_search_with_score, all types, top_k).
  ollama   Python independent index of the same production corpus/chunking
           with EmbeddingGemma through Ollama /api/embed (document/query
           task prefixes applied in this script). Used for the Go/Python
           parity gate.
  go       Go knowledge store report produced by:
             brew retrieval-eval -golden tests/retrieval_golden.json -out report.json

All backends search with top_k=8 and no type filter / no deterministic
pins, so this gate isolates the embedding model and index port; M2 re-runs
with the deterministic pin/disambiguation layer added.

Metric definition (frozen here):
- R = rows with retrieval_scored=true (25 rows; off-topic rows 24 and 25 are
  end-to-end only).
- Hit@8 = fraction of R rows whose top-8 retrieved sources include at least
  one required source.
- Required-document Recall@8 (macro) = mean over R rows of
  |retrieved sources intersection required sources| / |required sources|.
  (Micro recall is reported too.)
- Per-row loss = a row that retrieved >=1 required source at baseline but
  retrieves none after the swap.

Gate pass requires Hit@8 = |R|/|R|, macro Recall@8 >= baseline, and zero
per-row losses. Parity pass requires ordered top-8 source IDs identical and
scores within 1e-4 on all golden rows between the Go report and the Python
Ollama report.

Usage:
  .venv\\Scripts\\python.exe tests\\retrieval_gate.py minilm --out report.json
  .venv\\Scripts\\python.exe tests\\retrieval_gate.py ollama --out report.json
  .venv\\Scripts\\python.exe tests\\retrieval_gate.py gate \\
      --baseline baseline.json --candidate go.json --python python.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

DEFAULT_GOLDEN = ROOT / "tests" / "retrieval_golden.json"
GATE_TOP_K = 8
SCORE_TOLERANCE = 1e-4


def normalize_source(source: str) -> str:
    return str(source).replace("\\", "/")


def load_golden(path: Path) -> dict:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if "rows" not in data:
        raise SystemExit(f"{path}: missing 'rows'")
    for row in data["rows"]:
        row.setdefault("retrieval_scored", bool(row.get("required_sources")))
        row["required_sources"] = [normalize_source(s) for s in row.get("required_sources", [])]
    return data


def load_report(path: Path) -> dict:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    for row in data.get("rows", []):
        for hit in row.get("results", []):
            hit["source"] = normalize_source(hit.get("source", ""))
    return data


DEFAULT_QUERY_TEMPLATE = (
    "Instruct: Given a brewing question, retrieve relevant brewing documents "
    "that answer the question\nQuery: {text}"
)
DEFAULT_DOCUMENT_TEMPLATE = "{text}"


def load_cfg_file(path: Path) -> dict:
    """Load a config.yaml path resolving relative data_dirs against its dir."""
    import yaml

    cfg_path = Path(path).resolve()
    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    root = cfg_path.parent
    data_dirs = []
    for entry in raw.get("data_dirs") or []:
        p = Path(entry)
        data_dirs.append(p if p.is_absolute() else (root / p))
    raw["data_dirs"] = data_dirs
    return raw


def ollama_url_from_config(cfg: dict) -> str:
    return str(cfg.get("ollama_url") or "http://localhost:11434").rstrip("/")


def knowledge_settings(cfg: dict) -> tuple[str, str]:
    knowledge = cfg.get("knowledge") or {}
    model = str(knowledge.get("embedding_model") or cfg.get("embedding_model") or "")
    generation = str(knowledge.get("generation_id") or "1")
    if not model:
        raise SystemExit("no embedding model configured")
    return model, generation


def embedding_templates(cfg: dict) -> tuple[str, str]:
    knowledge = cfg.get("knowledge") or {}
    query_t = str(knowledge.get("query_template") or DEFAULT_QUERY_TEMPLATE)
    doc_t = str(knowledge.get("document_template") or DEFAULT_DOCUMENT_TEMPLATE)
    return query_t, doc_t


def document_input(title: str | None, content: str, template: str = DEFAULT_DOCUMENT_TEMPLATE) -> str:
    t = str(title or "").strip()
    if not t:
        t = "none"
    return template.replace("{title}", t).replace("{text}", content)


def query_input(question: str, template: str = DEFAULT_QUERY_TEMPLATE) -> str:
    return template.replace("{text}", question)


# ---------------------------------------------------------------------------
# minilm backend
# ---------------------------------------------------------------------------


def build_minilm_report(golden: dict, top_k: int) -> dict:
    import rag  # local import: loads langchain/chroma stack

    cfg = rag.load_config()
    vs = rag._get_vectorstore()
    rows = []
    for grow in golden["rows"]:
        q = grow["question"]
        hits = vs.similarity_search_with_score(q, k=top_k, filter=None)
        results = []
        for rank, (doc, distance) in enumerate(hits, 1):
            meta = doc.metadata or {}
            results.append(
                {
                    "rank": rank,
                    "source": normalize_source(meta.get("source", "")),
                    "title": meta.get("title", ""),
                    "type": meta.get("type", ""),
                    "score": float(distance),
                }
            )
        rows.append({"row": grow["row"], "question": q, "results": results})
        print(f"minilm row {grow['row']}: {len(results)} hits", file=sys.stderr)
    return {
        "backend": "python-minilm-chroma",
        "embedding_model": cfg.get("embedding_model", "all-MiniLM-L6-v2"),
        "dimensions": None,
        "generation_id": None,
        "top_k": top_k,
        "score_kind": "chroma_distance",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "rows": rows,
    }


# ---------------------------------------------------------------------------
# ollama backend (independent Python indexing, same chunking as ingest.py)
# ---------------------------------------------------------------------------


def embed_batch(ollama_url: str, model: str, inputs: list[str], timeout: int = 300) -> list[list[float]]:
    import requests

    resp = requests.post(
        f"{ollama_url}/api/embed",
        json={"model": model, "input": inputs},
        timeout=timeout,
    )
    if resp.status_code != 200:
        raise SystemExit(f"Ollama /api/embed HTTP {resp.status_code}: {resp.text[:500]}")
    body = resp.json()
    if body.get("error"):
        raise SystemExit(f"Ollama /api/embed error: {body['error']}")
    embeddings = body.get("embeddings") or []
    if len(embeddings) != len(inputs):
        raise SystemExit(f"Ollama returned {len(embeddings)} embeddings for {len(inputs)} inputs")
    return embeddings


def build_ollama_index(cfg: dict, model: str, batch_size: int, cache_path: Path | None):
    import numpy as np
    from ingest import chunk_documents, load_documents

    query_template, doc_template = embedding_templates(cfg)
    data_dirs = cfg.get("data_dirs") or []
    docs = load_documents(data_dirs)
    if not docs:
        raise SystemExit(f"no documents loaded from {data_dirs}")
    chunks, _n_split = chunk_documents(docs)
    inputs = [
        document_input((c.metadata or {}).get("title"), c.page_content, doc_template)
        for c in chunks
    ]
    sources = [normalize_source((c.metadata or {}).get("source", "")) for c in chunks]
    titles = [str((c.metadata or {}).get("title", "")) for c in chunks]
    types = [str((c.metadata or {}).get("type", "")) for c in chunks]
    digest = hashlib.sha256()
    digest.update(model.encode("utf-8"))
    digest.update(b"\x00")
    digest.update(query_template.encode("utf-8"))
    for inp in inputs:
        digest.update(b"\x00")
        digest.update(inp.encode("utf-8"))
    content_hash = digest.hexdigest()

    if cache_path is not None:
        cache_path = Path(cache_path)
        if cache_path.suffix != ".npz":
            cache_path = cache_path.with_suffix(cache_path.suffix + ".npz")
        if cache_path.exists():
            try:
                with np.load(cache_path, allow_pickle=False) as data:
                    if (
                        str(data["content_hash"]) == content_hash
                        and str(data["model"]) == model
                        and data["vectors"].shape[0] == len(chunks)
                    ):
                        print(
                            f"ollama: loaded cached index {cache_path} ({len(chunks)} chunks)",
                            file=sys.stderr,
                        )
                        return (
                            data["vectors"].astype(np.float32),
                            [str(x) for x in data["sources"]],
                            [str(x) for x in data["titles"]],
                            [str(x) for x in data["types"]],
                        )
                    print("ollama: cache stale, rebuilding", file=sys.stderr)
            except Exception as exc:  # noqa: BLE001
                print(f"ollama: cannot use cache ({exc}); rebuilding", file=sys.stderr)

    print(
        f"ollama: embedding {len(chunks)} chunks with {model} via {cfg.get('ollama_url', 'http://localhost:11434')}",
        file=sys.stderr,
    )
    ollama_url = ollama_url_from_config(cfg)
    vectors: list[list[float]] = []
    for start in range(0, len(chunks), batch_size):
        batch = inputs[start : start + batch_size]
        vectors.extend(embed_batch(ollama_url, model, batch))
        print(f"  embedded {min(start + batch_size, len(chunks))}/{len(chunks)}", file=sys.stderr)
    matrix = np.asarray(vectors, dtype=np.float32)
    if matrix.ndim != 2 or matrix.shape[0] != len(chunks):
        raise SystemExit(f"bad embedding matrix shape {matrix.shape} for {len(chunks)} chunks")
    if cache_path is not None:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        np.savez(
            cache_path,
            vectors=matrix,
            sources=np.array(sources),
            titles=np.array(titles),
            types=np.array(types),
            content_hash=np.array(content_hash),
            model=np.array(model),
        )
        print(f"ollama: wrote index cache {cache_path}", file=sys.stderr)
    return matrix, sources, titles, types


def build_ollama_report(
    golden: dict, top_k: int, batch_size: int, cache_path: Path | None, config_path: Path
) -> dict:
    import numpy as np

    cfg = load_cfg_file(config_path)
    model, generation = knowledge_settings(cfg)
    query_template, _doc_template = embedding_templates(cfg)
    vectors, sources, titles, types = build_ollama_index(cfg, model, batch_size, cache_path)
    norms = np.linalg.norm(vectors.astype(np.float64), axis=1)
    ollama_url = ollama_url_from_config(cfg)
    rows = []
    for grow in golden["rows"]:
        q = grow["question"]
        qvec = np.asarray(
            embed_batch(ollama_url, model, [query_input(q, query_template)])[0],
            dtype=np.float32,
        )
        qnorm = float(np.linalg.norm(qvec.astype(np.float64)))
        dots = vectors.astype(np.float64) @ qvec.astype(np.float64)
        scores = np.zeros(len(dots), dtype=np.float64)
        valid = (norms > 0) & (qnorm > 0)
        scores[valid] = dots[valid] / (norms[valid] * qnorm)
        order = np.argsort(-scores, kind="stable")[:top_k]
        results = []
        for rank, idx in enumerate(order, 1):
            results.append(
                {
                    "rank": rank,
                    "source": sources[int(idx)],
                    "title": titles[int(idx)],
                    "type": types[int(idx)],
                    "score": float(scores[int(idx)]),
                }
            )
        rows.append({"row": grow["row"], "question": q, "results": results})
        print(f"ollama row {grow['row']}: top={results[0]['source'] if results else '-'}", file=sys.stderr)
    return {
        "backend": "python-ollama-embedding",
        "embedding_model": model,
        "dimensions": int(vectors.shape[1]),
        "generation_id": generation,
        "top_k": top_k,
        "score_kind": "cosine_similarity",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "rows": rows,
    }


# ---------------------------------------------------------------------------
# evaluation + gates
# ---------------------------------------------------------------------------


def evaluate_report(golden: dict, report: dict) -> dict:
    report_rows = {int(r["row"]): r for r in report.get("rows", [])}
    rows_out = []
    for grow in golden["rows"]:
        if not grow.get("retrieval_scored"):
            continue
        row_num = int(grow["row"])
        required = list(dict.fromkeys(grow["required_sources"]))
        rep = report_rows.get(row_num, {"results": []})
        retrieved_all = [normalize_source(h["source"]) for h in rep.get("results", [])]
        retrieved_top = retrieved_all[:GATE_TOP_K]
        retrieved_set = set(retrieved_top)
        matched = [s for s in required if s in retrieved_set]
        missing = [s for s in required if s not in retrieved_set]
        rows_out.append(
            {
                "row": row_num,
                "question": grow["question"],
                "hit_at_8": bool(matched),
                "required_count": len(required),
                "matched_count": len(matched),
                "recall_at_8": (len(matched) / len(required)) if required else 0.0,
                "matched_sources": matched,
                "missing_sources": missing,
                "top_sources": retrieved_top,
            }
        )
    scored = len(rows_out)
    hits = sum(1 for r in rows_out if r["hit_at_8"])
    total_required = sum(r["required_count"] for r in rows_out)
    total_matched = sum(r["matched_count"] for r in rows_out)
    recall_macro = (sum(r["recall_at_8"] for r in rows_out) / scored) if scored else 0.0
    recall_micro = (total_matched / total_required) if total_required else 0.0
    return {
        "backend": report.get("backend"),
        "embedding_model": report.get("embedding_model"),
        "scored_rows": scored,
        "hit_at_8": hits,
        "hit_at_8_rate": (hits / scored) if scored else 0.0,
        "recall_at_8_macro": recall_macro,
        "recall_at_8_micro": recall_micro,
        "rows": rows_out,
    }


def compare_retrieval_gate(golden: dict, baseline_report: dict, candidate_report: dict) -> dict:
    baseline = evaluate_report(golden, baseline_report)
    candidate = evaluate_report(golden, candidate_report)
    baseline_by_row = {r["row"]: r for r in baseline["rows"]}
    losses = []
    for crow in candidate["rows"]:
        brow = baseline_by_row.get(crow["row"])
        if brow and brow["hit_at_8"] and not crow["hit_at_8"]:
            losses.append({"row": crow["row"], "question": crow["question"]})
    scored = candidate["scored_rows"]
    hit_pass = candidate["hit_at_8"] == scored
    recall_pass = candidate["recall_at_8_macro"] + 1e-12 >= baseline["recall_at_8_macro"]
    loss_pass = len(losses) == 0
    return {
        "scored_rows": scored,
        "baseline": {k: baseline[k] for k in ("backend", "embedding_model", "hit_at_8", "hit_at_8_rate", "recall_at_8_macro", "recall_at_8_micro")},
        "candidate": {k: candidate[k] for k in ("backend", "embedding_model", "hit_at_8", "hit_at_8_rate", "recall_at_8_macro", "recall_at_8_micro")},
        "per_row_losses": losses,
        "hit_at_8_pass": hit_pass,
        "recall_pass": recall_pass,
        "no_losses_pass": loss_pass,
        "pass": bool(hit_pass and recall_pass and loss_pass),
        "per_row": {
            str(c["row"]): {
                "hit_at_8": c["hit_at_8"],
                "recall_at_8": c["recall_at_8"],
                "baseline_hit_at_8": baseline_by_row.get(c["row"], {}).get("hit_at_8"),
                "baseline_recall_at_8": baseline_by_row.get(c["row"], {}).get("recall_at_8"),
                "matched_sources": c["matched_sources"],
                "top_sources": c["top_sources"],
            }
            for c in candidate["rows"]
        },
    }


def compare_parity(golden: dict, report_a: dict, report_b: dict) -> dict:
    rows_a = {int(r["row"]): r for r in report_a.get("rows", [])}
    rows_b = {int(r["row"]): r for r in report_b.get("rows", [])}
    mismatches = []
    max_score_diff = 0.0
    checked = 0
    for grow in golden["rows"]:
        row = int(grow["row"])
        a = rows_a.get(row, {}).get("results", [])[:GATE_TOP_K]
        b = rows_b.get(row, {}).get("results", [])[:GATE_TOP_K]
        checked += 1
        sources_a = [normalize_source(h["source"]) for h in a]
        sources_b = [normalize_source(h["source"]) for h in b]
        row_ok = sources_a == sources_b and len(a) == len(b)
        diffs = []
        if row_ok:
            for ha, hb in zip(a, b):
                diff = abs(float(ha["score"]) - float(hb["score"]))
                diffs.append(diff)
                max_score_diff = max(max_score_diff, diff)
                if diff > SCORE_TOLERANCE:
                    row_ok = False
        if not row_ok:
            mismatches.append(
                {
                    "row": row,
                    "question": grow["question"],
                    "sources_a": sources_a,
                    "sources_b": sources_b,
                    "score_diffs": diffs,
                }
            )
    return {
        "rows_checked": checked,
        "rows_matched": checked - len(mismatches),
        "score_tolerance": SCORE_TOLERANCE,
        "max_score_diff": max_score_diff,
        "mismatches": mismatches,
        "pass": len(mismatches) == 0 and checked > 0,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def write_or_print(obj: dict, out: str | None) -> None:
    text = json.dumps(obj, ensure_ascii=False, indent=2) + "\n"
    if out:
        path = Path(out)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        print(f"wrote {path}", file=sys.stderr)
    else:
        sys.stdout.write(text)


def format_eval_summary(evaluation: dict) -> str:
    lines = [
        f"backend={evaluation['backend']} model={evaluation['embedding_model']}",
        f"Hit@8: {evaluation['hit_at_8']}/{evaluation['scored_rows']} "
        f"({evaluation['hit_at_8_rate'] * 100:.1f}%)",
        f"Recall@8 macro: {evaluation['recall_at_8_macro']:.4f} "
        f"micro: {evaluation['recall_at_8_micro']:.4f}",
    ]
    misses = [r for r in evaluation["rows"] if not r["hit_at_8"]]
    if misses:
        lines.append("Hit@8 misses:")
        for r in misses:
            lines.append(f"  row {r['row']}: {r['question']} | required={r['required_count']} top={r['top_sources'][:3]}")
    return "\n".join(lines)


def cmd_minilm(args: argparse.Namespace) -> int:
    golden = load_golden(args.golden)
    report = build_minilm_report(golden, args.top_k)
    write_or_print(report, args.out)
    if args.out:
        evaluation = evaluate_report(golden, report)
        print(format_eval_summary(evaluation))
    return 0


def cmd_ollama(args: argparse.Namespace) -> int:
    golden = load_golden(args.golden)
    report = build_ollama_report(
        golden, args.top_k, args.batch_size, args.cache_index, args.config
    )
    write_or_print(report, args.out)
    if args.out:
        evaluation = evaluate_report(golden, report)
        print(format_eval_summary(evaluation))
    return 0


def cmd_evaluate(args: argparse.Namespace) -> int:
    golden = load_golden(args.golden)
    report = load_report(args.report)
    evaluation = evaluate_report(golden, report)
    print(format_eval_summary(evaluation))
    if args.out:
        write_or_print(evaluation, args.out)
    return 0


def cmd_gate(args: argparse.Namespace) -> int:
    golden = load_golden(args.golden)
    baseline_report = load_report(args.baseline)
    candidate_report = load_report(args.candidate)
    gate = compare_retrieval_gate(golden, baseline_report, candidate_report)
    summary: dict = {"retrieval_gate": gate}
    ok = gate["pass"]
    print("=== Retrieval gate ===")
    print(format_eval_summary(evaluate_report(golden, baseline_report)))
    print(format_eval_summary(evaluate_report(golden, candidate_report)))
    print(
        f"Hit@8 gate: {'PASS' if gate['hit_at_8_pass'] else 'FAIL'} "
        f"({gate['candidate']['hit_at_8']}/{gate['scored_rows']})"
    )
    print(
        f"Recall@8 gate: {'PASS' if gate['recall_pass'] else 'FAIL'} "
        f"(candidate {gate['candidate']['recall_at_8_macro']:.4f} vs baseline "
        f"{gate['baseline']['recall_at_8_macro']:.4f})"
    )
    print(f"Per-row losses: {'PASS' if gate['no_losses_pass'] else 'FAIL'} ({len(gate['per_row_losses'])})")
    for loss in gate["per_row_losses"]:
        print(f"  LOSS row {loss['row']}: {loss['question']}")
    if args.python:
        python_report = load_report(args.python)
        parity = compare_parity(golden, candidate_report, python_report)
        summary["parity_gate"] = parity
        ok = ok and parity["pass"]
        print("=== Go/Python parity gate ===")
        print(
            f"Parity: {'PASS' if parity['pass'] else 'FAIL'} "
            f"({parity['rows_matched']}/{parity['rows_checked']} rows, max score diff "
            f"{parity['max_score_diff']:.2e}, tolerance {parity['score_tolerance']:.0e})"
        )
        for mm in parity["mismatches"][:10]:
            print(f"  row {mm['row']}: {mm['question']}\n    go={mm['sources_a']}\n    py={mm['sources_b']}")
    summary["pass"] = bool(ok)
    if args.out:
        write_or_print(summary, args.out)
    print(f"GATE: {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    p_minilm = sub.add_parser("minilm", help="evaluate the Python Chroma/MiniLM baseline")
    p_minilm.add_argument("--golden", type=Path, default=DEFAULT_GOLDEN)
    p_minilm.add_argument("--top-k", type=int, default=GATE_TOP_K)
    p_minilm.add_argument("--out", default=None)
    p_minilm.set_defaults(func=cmd_minilm)

    p_ollama = sub.add_parser("ollama", help="build an independent Python Ollama-embedding index and evaluate it")
    p_ollama.add_argument("--golden", type=Path, default=DEFAULT_GOLDEN)
    p_ollama.add_argument("--config", type=Path, default=ROOT / "config.yaml")
    p_ollama.add_argument("--top-k", type=int, default=GATE_TOP_K)
    p_ollama.add_argument("--batch-size", type=int, default=16)
    p_ollama.add_argument("--cache-index", type=Path, default=None)
    p_ollama.add_argument("--out", default=None)
    p_ollama.set_defaults(func=cmd_ollama)

    p_eval = sub.add_parser("evaluate", help="evaluate one report against the golden set")
    p_eval.add_argument("--golden", type=Path, default=DEFAULT_GOLDEN)
    p_eval.add_argument("--report", type=Path, required=True)
    p_eval.add_argument("--out", default=None)
    p_eval.set_defaults(func=cmd_evaluate)

    p_gate = sub.add_parser("gate", help="run retrieval + optional Go/Python parity gate")
    p_gate.add_argument("--golden", type=Path, default=DEFAULT_GOLDEN)
    p_gate.add_argument("--baseline", type=Path, required=True)
    p_gate.add_argument("--candidate", type=Path, required=True)
    p_gate.add_argument("--python", type=Path, default=None)
    p_gate.add_argument("--out", default=None)
    p_gate.set_defaults(func=cmd_gate)

    args = parser.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
