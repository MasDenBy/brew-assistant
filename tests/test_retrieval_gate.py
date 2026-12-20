"""Offline checks for the M0 retrieval gate metric functions.

Run: .venv\\Scripts\\python.exe tests\\test_retrieval_gate.py
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import retrieval_gate as rg  # noqa: E402


def _report(backend, rows):
    return {"backend": backend, "embedding_model": "m", "rows": rows}


def _results(sources_and_scores):
    return [
        {"rank": i, "source": s, "title": "", "type": "", "score": score}
        for i, (s, score) in enumerate(sources_and_scores, 1)
    ]


def test_matches_are_source_normalized():
    assert rg.normalize_source("a\\b\\c.md") == "a/b/c.md"


def test_templates_match_server_defaults():
    q = rg.query_input("Cascade?")
    assert q == (
        "Instruct: Given a brewing question, retrieve relevant brewing documents "
        "that answer the question\nQuery: Cascade?"
    )
    assert rg.document_input("Cascade Hops", "body") == "body"
    assert (
        rg.document_input(
            None, "body", template="title: {title} | text: {text}"
        )
        == "title: none | text: body"
    )


def test_constants():
    assert rg.GATE_TOP_K == 8
    assert rg.SCORE_TOLERANCE == 1e-4


def test_evaluate_report_metrics():
    golden = {
        "rows": [
            {"row": 1, "question": "q1", "retrieval_scored": True, "required_sources": ["a.md", "b.md"]},
            {"row": 2, "question": "q2", "retrieval_scored": True, "required_sources": ["c.md"]},
            {"row": 3, "question": "off", "retrieval_scored": False, "required_sources": []},
        ]
    }
    report = _report(
        "x",
        [
            {"row": 1, "question": "q1", "results": _results([("a.md", 1.0), ("z.md", 0.5)])},
            {"row": 2, "question": "q2", "results": _results([("c.md", 1.0)])},
            {"row": 3, "question": "off", "results": _results([("z.md", 1.0)])},
        ],
    )
    ev = rg.evaluate_report(golden, report)
    assert ev["scored_rows"] == 2
    assert ev["hit_at_8"] == 2
    assert ev["recall_at_8_macro"] == (0.5 + 1.0) / 2
    assert ev["recall_at_8_micro"] == 2 / 3
    assert ev["rows"][0]["matched_sources"] == ["a.md"]
    assert ev["rows"][0]["missing_sources"] == ["b.md"]


def test_retrieval_gate_pass_and_loss_detection():
    golden = {
        "rows": [
            {"row": 1, "question": "q1", "retrieval_scored": True, "required_sources": ["a.md", "b.md"]},
            {"row": 2, "question": "q2", "retrieval_scored": True, "required_sources": ["c.md"]},
        ]
    }
    baseline = _report(
        "base",
        [
            {"row": 1, "question": "q1", "results": _results([("a.md", 0.9)])},
            {"row": 2, "question": "q2", "results": _results([("x.md", 0.9)])},
        ],
    )
    candidate = _report(
        "cand",
        [
            {"row": 1, "question": "q1", "results": _results([("a.md", 0.9), ("b.md", 0.8)])},
            {"row": 2, "question": "q2", "results": _results([("c.md", 0.9)])},
        ],
    )
    gate = rg.compare_retrieval_gate(golden, baseline, candidate)
    assert gate["hit_at_8_pass"]
    assert gate["recall_pass"]
    assert gate["no_losses_pass"]
    assert gate["pass"]

    # Candidate misses row 1 (baseline hit): hit gate fails and loss recorded.
    candidate_loss = _report(
        "cand",
        [
            {"row": 1, "question": "q1", "results": _results([("x.md", 0.9)])},
            {"row": 2, "question": "q2", "results": _results([("c.md", 0.9)])},
        ],
    )
    gate_loss = rg.compare_retrieval_gate(golden, baseline, candidate_loss)
    assert not gate_loss["hit_at_8_pass"]
    assert not gate_loss["no_losses_pass"]
    assert [loss["row"] for loss in gate_loss["per_row_losses"]] == [1]
    assert not gate_loss["pass"]


def test_parity_gate_source_order_and_score_tolerance():
    golden = {
        "rows": [
            {"row": 1, "question": "q1"},
            {"row": 2, "question": "q2"},
        ]
    }
    go = _report(
        "go",
        [
            {"row": 1, "question": "q1", "results": _results([("a.md", 0.9), ("b.md", 0.8)])},
            {"row": 2, "question": "q2", "results": _results([("c.md", 0.7)])},
        ],
    )
    py = _report(
        "py",
        [
            {"row": 1, "question": "q1", "results": _results([("a.md", 0.90005), ("b.md", 0.79995)])},
            {"row": 2, "question": "q2", "results": _results([("c.md", 0.70009)])},
        ],
    )
    parity = rg.compare_parity(golden, go, py)
    assert parity["pass"]
    assert parity["rows_matched"] == 2
    assert parity["max_score_diff"] < rg.SCORE_TOLERANCE

    # Score beyond tolerance fails parity.
    off = _report(
        "py",
        [
            {"row": 1, "question": "q1", "results": _results([("a.md", 0.9002), ("b.md", 0.8)])},
            {"row": 2, "question": "q2", "results": _results([("c.md", 0.7)])},
        ],
    )
    assert not rg.compare_parity(golden, go, off)["pass"]

    # Different source order fails parity.
    swapped = _report(
        "py",
        [
            {"row": 1, "question": "q1", "results": _results([("b.md", 0.9), ("a.md", 0.8)])},
            {"row": 2, "question": "q2", "results": _results([("c.md", 0.7)])},
        ],
    )
    assert not rg.compare_parity(golden, go, swapped)["pass"]


def main() -> None:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for test in tests:
        test()
        print(f"PASS: {test.__name__}")
    print(f"ALL {len(tests)} PASSED")


if __name__ == "__main__":
    main()
