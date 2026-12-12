"""Shared configuration loader for brew-assistant.

Reads config.yaml once and resolves relative paths against the project root.
The Ollama model name lives only in config.yaml — never hardcode it in code.
Credentials live in the environment / a gitignored `.env`, loaded here so
every entry point (app, sync CLI, tests) sees them (plan §12).
"""
import os
from pathlib import Path

import yaml
from dotenv import load_dotenv

load_dotenv()  # no-op when no .env exists; never an error

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.yaml"


def load_config() -> dict:
    """Load config.yaml and resolve path values to absolute paths.

    Resolves single paths (`data_dir`, `chroma_dir`, `collect_dest`,
    `user_db`, `chat_db`) and the `data_dirs` list (relative entries resolve
    against the project root; absolute entries — e.g. a UNC share — are kept
    as-is).
    """
    with open(CONFIG_PATH, encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    for key in ("data_dir", "chroma_dir", "collect_dest", "user_db", "chat_db"):
        if key in cfg:
            path = Path(cfg[key])
            if not path.is_absolute():
                cfg[key] = ROOT / path
    if "data_dirs" in cfg:
        cfg["data_dirs"] = [
            Path(entry) if Path(entry).is_absolute() else ROOT / Path(entry)
            for entry in cfg["data_dirs"]
        ]
    return cfg


def model_settings(cfg: dict, name: str) -> dict:
    """Effective settings for one chat model (per-model overrides over globals).

    `cfg["models"]` maps a model name to experimental overrides for the keys it
    carries (`temperature`, `num_ctx`, …); every other global key falls through.
    Unknown model names get the global settings unchanged.

    `reasoning` defaults to False (thinking models must not spend the answer's
    context budget on hidden reasoning — their thinking tokens stream as empty
    chunks and can leave the visible answer empty). Set `reasoning: true`
    globally or per model to let a thinking model think.
    """
    overrides = (cfg.get("models") or {}).get(name) or {}
    defaults = {
        "temperature": overrides.get("temperature", cfg["temperature"]),
        "num_ctx": overrides.get("num_ctx", cfg["num_ctx"]),
        "reasoning": overrides.get("reasoning", cfg.get("reasoning", False)),
    }
    return defaults


BREWFATHER_SYNC_DEFAULTS = {
    "ttl_minutes": 60,             # skip a resource younger than this
    "warn_after_minutes": 1440,    # answers say data is stale past this
    "sync_on_first_connect": True, # one setup sync when no cache exists
    "page_size": 50,
    "max_requests_per_run": 60,
    "request_timeout_s": 20,
    "min_request_interval_s": 0.2,
}


def brewfather_settings(cfg: dict) -> dict:
    """Effective Brewfather integration settings, defaults filled (plan §12).

    Missing `integrations.brewfather` means disabled — the app runs exactly
    as before the integration existed. Credential VALUES never appear here:
    they are read from the environment by `brewfather_credentials`.
    """
    block = ((cfg.get("integrations") or {}).get("brewfather")) or {}
    sync = {**BREWFATHER_SYNC_DEFAULTS, **(block.get("sync") or {})}
    return {
        "enabled": bool(block.get("enabled", False)),
        "base_url": block.get("base_url", "https://api.brewfather.app/v2"),
        "user_id_env": block.get("user_id_env", "BREWFATHER_USER_ID"),
        "api_key_env": block.get("api_key_env", "BREWFATHER_API_KEY"),
        "resources": block.get("resources", ["recipes", "inventory"]),
        "allow_writes": bool(block.get("allow_writes", False)),
        "write_mode": "create_recipe",  # MVP: the only valid value (plan §12)
        "sync": sync,
    }


def brewfather_credentials(settings: dict) -> tuple[str, str] | None:
    """(user_id, api_key) from the environment, or None when either is unset.

    Env var names come from config (`user_id_env` / `api_key_env`); the
    values themselves never touch config.yaml, logs, or the database.
    """
    user_id = os.environ.get(settings["user_id_env"], "")
    api_key = os.environ.get(settings["api_key_env"], "")
    if user_id and api_key:
        return user_id, api_key
    return None
