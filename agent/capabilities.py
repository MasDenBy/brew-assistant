"""Detect model tool support from Ollama's `/api/show` capabilities.

The tool path is detected, never assumed (PERSONAL_DATA_PLAN.md §9.2, §18.6):

- `POST /api/show` returns a `capabilities` array; `tools` in it means the
  model tag advertises tool calling (verified 2026-11-26: all five
  configured models do).
- An explicit `models.<name>.supports_tools` in config.yaml WINS over the
  probe — for an old Ollama without a `capabilities` field, or a tag whose
  metadata disagrees with reality.
- Unreachable Ollama → None ("unknown"), never a crash; the UI shows the
  prefetch-only warning and the model stays usable.

The probe result is cached per model tag (server state changes only when
models are pulled/updated); `reset_cache()` after model changes.
"""
from __future__ import annotations

from functools import lru_cache

import requests

from config import load_config

OLLAMA_SHOW_URL = "http://localhost:11434/api/show"
PROBE_TIMEOUT_S = 5


def probe_supports_tools(model: str, url: str = OLLAMA_SHOW_URL,
                         timeout: float = PROBE_TIMEOUT_S) -> bool | None:
    """True/False from /api/show `capabilities`; None when undetectable."""
    try:
        response = requests.post(url, json={"model": model}, timeout=timeout)
        response.raise_for_status()
        capabilities = response.json().get("capabilities") or []
        return "tools" in capabilities
    except Exception:  # noqa: BLE001 — unreachable/older Ollama is "unknown"
        return None


@lru_cache(maxsize=64)
def _probe_cached(model: str) -> bool | None:
    return probe_supports_tools(model)


def reset_cache() -> None:
    """Drop the per-model probe cache (after pulling/updating models)."""
    _probe_cached.cache_clear()


def supports_tools(model: str, cfg: dict | None = None) -> bool | None:
    """Resolution order (plan §18.6): explicit config override > probe.

    Returns True/False, or None when nothing is knowable (no override, and
    the probe could not reach Ollama or got no capabilities field).
    """
    cfg = cfg or load_config()
    override = ((cfg.get("models") or {}).get(model) or {}).get("supports_tools")
    if override is not None:
        return bool(override)
    return _probe_cached(model)
