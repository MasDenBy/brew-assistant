"""Subprocess entry point for a Brewfather sync.

    python -m integrations.brewfather.sync_cli [--force] [--resources ...]

Prints exactly ONE JSON line (a SyncReport dict, or an error dict with a
`status` field) on stdout for the UI subprocess to parse — the same pattern
as re-ingest. Any diagnostic output goes to stderr, never stdout.

Exit codes: 0 ok/partial; 3 integration disabled; 4 missing credentials;
5 sync failed; 2 bad arguments.
"""
from __future__ import annotations

import argparse
import json
import sys

ROOT = __file__.split("integrations")[0]
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)  # noqa: E402 — must run before local imports

from config import brewfather_credentials, brewfather_settings, load_config  # noqa: E402
from integrations.brewfather.client import BrewfatherClient  # noqa: E402
from integrations.brewfather.provider import BrewfatherProvider  # noqa: E402
from personal import db  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sync Brewfather data to the local store.")
    parser.add_argument("--force", action="store_true",
                        help="sync even if a resource is younger than ttl_minutes")
    parser.add_argument("--resources", nargs="*", default=None,
                        help="subset: recipes, inventory (expands to the 4 kinds)")
    args = parser.parse_args(argv)

    def emit(payload: dict) -> None:
        print(json.dumps(payload), flush=True)

    settings = brewfather_settings(load_config())
    if not settings["enabled"]:
        emit({"provider": "brewfather", "status": "disabled",
              "detail": "integrations.brewfather.enabled is false in config.yaml"})
        return 3
    credentials = brewfather_credentials(settings)
    if credentials is None:
        emit({"provider": "brewfather", "status": "missing_credentials",
              "detail": f"set {settings['user_id_env']} and {settings['api_key_env']} "
                        "in the environment or .env"})
        return 4

    user_id, api_key = credentials
    client = BrewfatherClient(
        user_id, api_key,
        base_url=settings["base_url"],
        allow_writes=settings["allow_writes"],
        timeout_s=settings["sync"]["request_timeout_s"],
        page_size=settings["sync"]["page_size"],
        max_requests_per_run=settings["sync"]["max_requests_per_run"],
        min_request_interval_s=settings["sync"]["min_request_interval_s"],
    )
    provider = BrewfatherProvider(client, db_path=db.resolve_db_path(), settings=settings)
    try:
        report = provider.sync(resources=args.resources, force=args.force)
    except Exception as exc:  # noqa: BLE001 — the UI needs a JSON line, not a traceback
        emit({"provider": "brewfather", "status": "failed",
              "detail": f"{type(exc).__name__}: {exc}"})
        return 5
    emit(report.to_dict())
    return 0 if report.status in ("ok", "partial") else 5


if __name__ == "__main__":
    sys.exit(main())
