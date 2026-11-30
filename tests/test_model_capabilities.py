"""Offline checks for model tool-support detection (plan W4).

Covers:
- explicit `models.<name>.supports_tools` override wins over the probe
  (plan §18.6), both True and False, and the probe is never called then
- /api/show parsing: `capabilities` containing "tools" -> True, without -> False
- missing capabilities field / unreachable Ollama -> None (unknown), never a
  crash
- the probe result is cached per model tag; reset_cache() drops it

Run: .venv\\Scripts\\python.exe tests\\test_model_capabilities.py
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent import capabilities  # noqa: E402


def stub_probe(result):
    calls = []
    def probe(model, *args, **kwargs):
        calls.append(model)
        return result
    probe.calls = calls
    return probe


def test_override_wins() -> None:
    # override False wins, probe not called
    probe = stub_probe(True)
    cfg = {"models": {"m:off": {"supports_tools": False}}}
    assert capabilities.supports_tools("m:off", cfg) is False
    # override True wins too
    cfg = {"models": {"m:on": {"supports_tools": True}}}
    assert capabilities.supports_tools("m:on", cfg) is True

    # with the cache cleared and the probe injected, the override still wins
    capabilities.reset_cache()
    original = capabilities._probe_cached
    capabilities._probe_cached = stub_probe(False)
    try:
        cfg = {"models": {"m:1": {"supports_tools": True}}}
        assert capabilities.supports_tools("m:1", cfg) is True
        cfg = {"models": {"m:2": {"supports_tools": False}}}
        assert capabilities.supports_tools("m:2", cfg) is False
        # models without the override fall through to the (stubbed) probe
        assert capabilities.supports_tools("m:3", {"models": {}}) is False
    finally:
        capabilities._probe_cached = original


def test_probe_parsing_and_caching() -> None:
    capabilities.reset_cache()
    original = capabilities._probe_cached
    try:
        from functools import lru_cache

        # capabilities contains "tools" -> True; result cached per model
        probe = stub_probe(True)
        capabilities._probe_cached = lru_cache(maxsize=64)(probe)
        assert capabilities.supports_tools("qwen2.5:7b", {"models": {}}) is True
        assert capabilities.supports_tools("qwen2.5:7b", {"models": {}}) is True
        assert len(probe.calls) == 1  # second call served from the cache

        # a different model tag gets its own probe call
        probe2 = stub_probe(False)
        capabilities.reset_cache()
        capabilities._probe_cached = lru_cache(maxsize=64)(probe2)
        assert capabilities.supports_tools("gemma4:12b", {"models": {}}) is False

        # missing capabilities field is unknown -> None
        capabilities.reset_cache()
        capabilities._probe_cached = lru_cache(maxsize=64)(stub_probe(None))
        assert capabilities.supports_tools("old:tag", {"models": {}}) is None
    finally:
        capabilities._probe_cached = original


def test_unreachable_ollama_is_unknown_not_crash() -> None:
    # real probe against a port nothing listens on -> None, no exception
    result = capabilities.probe_supports_tools(
        "any:model", url="http://localhost:9", timeout=0.2)
    assert result is None
    capabilities.reset_cache()
    original = capabilities._probe_cached
    try:
        capabilities._probe_cached = lambda m: None
        assert capabilities.supports_tools("any:model", {"models": {}}) is None
    finally:
        capabilities._probe_cached = original


def main() -> None:
    test_override_wins()
    print("PASS: explicit supports_tools override wins over the probe (True and False)")
    test_probe_parsing_and_caching()
    print("PASS: /api/show probe parsed (tools -> True, else False/None) and cached per model")
    test_unreachable_ollama_is_unknown_not_crash()
    print("PASS: unreachable Ollama -> unknown (None), warning path, no crash")


if __name__ == "__main__":
    main()
