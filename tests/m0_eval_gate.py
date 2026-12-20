"""M0 end-to-end acceptance gate under fixed run conditions.

Runs the 27 non-MANUAL rows of tests/eval_questions.csv (rows 11 and 13 are
MANUAL and excluded) plus the 3 multi-turn rows of eval_conversations.csv
(reported separately) through the Python reference prompt/orchestration code
with:
  - same production corpus and chunking (collected_data, 1811 chunks)
  - top_k = 8 from config, all search types
  - chat model from config (qwen2.5:7b), temperature 0
  - only the retrieval embedding backend changes:
      minilm  -> ChromaDB + all-MiniLM-L6-v2 (baseline)
      ollama  -> qwen3-embedding:0.6b through Ollama (independent Python
                 index; same chunker, templates, pins and disambiguation as
                 the reference rag.retrieve path)

It does NOT edit tests/eval_questions.csv or eval_conversations.csv; results
go to a JSON report given by --out.

Usage:
  .venv\\Scripts\\python.exe tests\\m0_eval_gate.py --backend minilm --out baseline.json
  .venv\\Scripts\\python.exe tests\\m0_eval_gate.py --backend ollama --out candidate.json \\
      --config config.yaml --cache-index qwen3-python-index.npz
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sys
import time
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

EVAL_CSV = ROOT / "tests" / "eval_questions.csv"
CONVERSATIONS_CSV = ROOT / "tests" / "eval_conversations.csv"
FIXED_TOP_K = 8
FIXED_TEMPERATURE = 0.0


class OllamaIndexVectorStore:
    """Minimal Chroma-compatible store backed by Python chunks + Ollama
    embeddings. Only the subset of methods rag.py uses is implemented."""

    def __init__(self, config_path: Path, cache_path: Path | None, top_k: int):
        import numpy as np
        from langchain_core.documents import Document

        import retrieval_gate as rg
        from ingest import chunk_documents, load_documents

        cfg = rg.load_cfg_file(config_path)
        self.model, self.generation = rg.knowledge_settings(cfg)
        self.query_template, doc_template = rg.embedding_templates(cfg)
        vectors, sources, titles, types = rg.build_ollama_index(
            cfg, self.model, int((cfg.get("knowledge") or {}).get("batch_size") or 16), cache_path
        )
        docs = load_documents(cfg.get("data_dirs") or [])
        chunks, _ = chunk_documents(docs)
        if len(chunks) != len(vectors):
            raise SystemExit(f"chunk/index length mismatch: {len(chunks)} vs {len(vectors)}")
        self.documents = [Document(page_content=c.page_content, metadata=dict(c.metadata)) for c in chunks]
        # Sanity-check index order against chunker metadata.
        for i, (src, chunk) in enumerate(zip(sources, chunks)):
            chunk_src = rg.normalize_source((chunk.metadata or {}).get("source", ""))
            if src != chunk_src:
                raise SystemExit(f"index source mismatch at {i}: {src} != {chunk_src}")
        self.vectors = vectors
        self.norms = np.linalg.norm(vectors.astype(np.float64), axis=1)
        self.ollama_url = rg.ollama_url_from_config(cfg)
        self.dimensions = int(vectors.shape[1])
        self.top_k = top_k
        self.np = np
        self.rg = rg

    def get(self, include=None, **_kwargs):
        out: dict = {}
        if include is None or "documents" in include:
            out["documents"] = [d.page_content for d in self.documents]
        if include is None or "metadatas" in include:
            out["metadatas"] = [d.metadata for d in self.documents]
        if include is None or "embeddings" in include:
            out["embeddings"] = [v.tolist() for v in self.vectors]
        return out

    def similarity_search(self, query: str, k: int = 4, filter=None):
        import numpy as np

        qvec = np.asarray(
            self.rg.embed_batch(
                self.ollama_url,
                self.model,
                [self.rg.query_input(query, self.query_template)],
            )[0],
            dtype=np.float32,
        )
        qnorm = float(np.linalg.norm(qvec.astype(np.float64)))
        dots = self.vectors.astype(np.float64) @ qvec.astype(np.float64)
        scores = np.zeros(len(dots), dtype=np.float64)
        valid = (self.norms > 0) & (qnorm > 0)
        scores[valid] = dots[valid] / (self.norms[valid] * qnorm)
        allowed = None
        if filter:
            # Chroma where clause: {"type": {"$in": [...]}}
            type_clause = filter.get("type") if isinstance(filter, dict) else None
            if isinstance(type_clause, dict) and "$in" in type_clause:
                allowed = set(str(t) for t in type_clause["$in"])
            elif isinstance(type_clause, str):
                allowed = {type_clause}
        order = np.argsort(-scores, kind="stable")
        result = []
        for idx in order:
            if allowed is not None and str((self.documents[int(idx)].metadata or {}).get("type", "")) not in allowed:
                continue
            result.append(self.documents[int(idx)])
            if len(result) >= k:
                break
        return result


def install_ollama_store(store: OllamaIndexVectorStore):
    import rag

    @lru_cache(maxsize=1)
    def _get_store():
        return store

    rag._get_vectorstore = _get_store
    rag.reset_caches()


def load_rows(path: Path) -> list[dict]:
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def run_eval(backend: str, config_path: Path, cache_path: Path | None, top_k: int, limit: int | None) -> dict:
    import rag
    from run_eval import EXCERPT_LEN, audit_citations, score

    cfg = rag.load_config()
    if int(cfg.get("top_k", 0)) != top_k:
        raise SystemExit(f"config top_k is {cfg.get('top_k')}, gate requires {top_k}")
    model = cfg["model"]
    store_info: dict = {}
    if backend == "ollama":
        store = OllamaIndexVectorStore(config_path, cache_path, top_k)
        install_ollama_store(store)
        store_info = {
            "embedding_model": store.model,
            "embedding_dimensions": store.dimensions,
            "generation_id": store.generation,
            "corpus_chunks": len(store.documents),
            "corpus_documents": None,
        }
        # Corpus document count from the same loader (for the report only).
        from ingest import load_documents

        store_info["corpus_documents"] = len(load_documents(cfg.get("data_dirs") or []))
    else:
        rag.reset_caches()
        vs = rag._get_vectorstore()
        chunks_count = len(vs.get(include=["metadatas"]).get("metadatas") or [])
        from ingest import load_documents

        store_info = {
            "embedding_model": cfg.get("embedding_model"),
            "embedding_dimensions": None,
            "generation_id": None,
            "corpus_chunks": chunks_count,
            "corpus_documents": len(load_documents(cfg.get("data_dirs") or [])),
        }

    conditions = {
        "chat_model": model,
        "temperature": FIXED_TEMPERATURE,
        "top_k": top_k,
        "types": None,
        "system_prompt_sha256": hashlib.sha256(rag.SYSTEM_PROMPT.encode("utf-8")).hexdigest(),
        **store_info,
    }
    print(f"conditions: {json.dumps(conditions)}", file=sys.stderr)

    all_rows = load_rows(EVAL_CSV)
    rows_report = []
    results = []
    citation_totals = {"OK": 0, "INVALID": 0}
    for idx, row in enumerate(all_rows, 1):
        expected = (row.get("expected_keywords") or "").strip()
        if expected.upper() == "MANUAL":
            continue  # excluded from the 27-row gate
        question = row["question"]
        print(f"[row {idx}] {question}", file=sys.stderr)
        t0 = time.time()
        answer, sources = rag.ask(question, temperature=FIXED_TEMPERATURE)
        verdict = score(answer, expected)
        findings = audit_citations(answer, sources)
        ok = sum(1 for _, v in findings if v == "OK")
        invalid = sum(1 for _, v in findings if v == "INVALID")
        citation_totals["OK"] += ok
        citation_totals["INVALID"] += invalid
        results.append(verdict)
        rows_report.append(
            {
                "row": idx,
                "question": question,
                "expected_keywords": expected,
                "pass_fail": verdict,
                "excerpt": " ".join(answer.split())[:EXCERPT_LEN],
                "citations_ok": ok,
                "citations_invalid": invalid,
                "top_sources": [s.get("source") for s in sources[:top_k]],
                "elapsed_s": round(time.time() - t0, 2),
            }
        )
        if limit is not None and len(rows_report) >= limit:
            print(f"  -> {verdict} (limit {limit} reached)", file=sys.stderr)
            break
        print(f"  -> {verdict} (ok={ok} invalid={invalid}, {time.time() - t0:.1f}s)", file=sys.stderr)

    summary = {
        "non_manual_total": len(rows_report),
        "pass": results.count("PASS"),
        "fail": results.count("FAIL"),
        "manual": 0,
        "citations_ok": citation_totals["OK"],
        "citations_invalid": citation_totals["INVALID"],
    }

    conv_report = []
    conv_results = []
    conv_citations_invalid = 0
    if limit is None and CONVERSATIONS_CSV.exists():
        for idx, row in enumerate(load_rows(CONVERSATIONS_CSV), 1):
            turns = json.loads(row["turns"])
            print(f"[conversation {idx}] {turns[0]['question']}", file=sys.stderr)
            history: list[tuple[str, str]] = []
            answer, sources = "", []
            for turn in turns:
                answer, sources = rag.ask(turn["question"], history=history, temperature=FIXED_TEMPERATURE)
                history.append(("user", turn["question"]))
                history.append(("assistant", answer))
            verdict = score(answer, (row.get("expected_keywords") or "").strip())
            findings = audit_citations(answer, sources)
            ok = sum(1 for _, v in findings if v == "OK")
            invalid = sum(1 for _, v in findings if v == "INVALID")
            conv_citations_invalid += invalid
            conv_results.append(verdict)
            conv_report.append(
                {
                    "conversation": idx,
                    "first_question": turns[0]["question"],
                    "pass_fail": verdict,
                    "excerpt": " ".join(answer.split())[:EXCERPT_LEN],
                    "citations_ok": ok,
                    "citations_invalid": invalid,
                }
            )
            print(f"  -> {verdict} (ok={ok} invalid={invalid})", file=sys.stderr)
    conv_summary = {
        "total": len(conv_report),
        "pass": conv_results.count("PASS"),
        "fail": conv_results.count("FAIL"),
        "citations_invalid": conv_citations_invalid,
    }

    gate_pass = (
        summary["non_manual_total"] == 27
        and summary["fail"] == 0
        and summary["pass"] == 27
        and summary["citations_invalid"] == 0
        and (not conv_report or (conv_summary["pass"] == conv_summary["total"] and conv_summary["citations_invalid"] == 0))
    )
    return {
        "backend": f"python-reference+{backend}",
        "conditions": conditions,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "rows": rows_report,
        "summary": summary,
        "conversations": conv_report,
        "conversations_summary": conv_summary,
        "pass": bool(gate_pass),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--backend", choices=("minilm", "ollama"), required=True)
    parser.add_argument("--config", type=Path, default=ROOT / "config.yaml")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--top-k", type=int, default=FIXED_TOP_K)
    parser.add_argument("--cache-index", type=Path, default=None)
    parser.add_argument("--limit", type=int, default=None, help="debug: run only the first N scored rows")
    args = parser.parse_args()
    report = run_eval(args.backend, args.config, args.cache_index, args.top_k, args.limit)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    s = report["summary"]
    c = report["conversations_summary"]
    print(
        f"{report['backend']}: {s['pass']}/{s['non_manual_total']} PASS, {s['fail']} FAIL, "
        f"citations {s['citations_ok']} OK / {s['citations_invalid']} INVALID; "
        f"conversations {c['pass']}/{c['total']} PASS"
    )
    print(f"GATE: {'PASS' if report['pass'] else 'FAIL'}")
    return 0 if report["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
