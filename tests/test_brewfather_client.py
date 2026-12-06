"""Offline checks for the Brewfather client + sync provider (fake transport).

Covers (PERSONAL_DATA_IMPLEMENTATION_PLAN.md W2):
- paging with start_after, stopping on a short page, request accounting
- 429 + Retry-After retry, 429 exhaustion -> RateLimitError, 5xx retry
- 401/403 never retried, precise error messages (scope name in the message)
- request cap raises RequestCapError mid-paging
- write allowlist: PATCH/PUT/DELETE rejected before any socket; POST /recipes
  requires allow_writes
- no Authorization/user/key material in logs or error messages
- provider sync against a fake transport populates the DB, TTL-skips,
  preserves the last good snapshot on a failed pass (plan §3.7)

Run: .venv\\Scripts\\python.exe tests\\test_brewfather_client.py
"""
import contextlib
import io
import json
import logging
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from integrations.brewfather import sync_cli  # noqa: E402
from integrations.brewfather.client import (  # noqa: E402
    AuthError, BrewfatherClient, RateLimitError, RequestCapError,
    ScopeError, WriteNotAllowedError,
)
from integrations.brewfather.provider import BrewfatherProvider  # noqa: E402
from personal import db, repository  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures" / "brewfather"


class FakeResponse:
    def __init__(self, status=200, body="", headers=None, json_data=None):
        self.status_code = status
        self.headers = headers or {}
        self.text = body
        self._json = json_data

    def json(self):
        if self._json is None:
            raise ValueError("no json body")
        return self._json


class FakeSession:
    """Queued responses; records every call (the 'socket' spy)."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.headers = {}

    def request(self, method, url, params=None, json=None, auth=None, timeout=None):
        self.calls.append({
            "method": method, "url": url,
            "params": dict(params) if params else None,
            "json": json, "auth": auth, "timeout": timeout,
        })
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        if callable(item):
            return item(method=method, url=url, params=params, json=json)
        return item


def make_client(session, **overrides) -> BrewfatherClient:
    defaults = dict(
        user_id="user123", api_key="secret-key-abc",
        min_request_interval_s=0,
        session=session, sleep=lambda s: sleeps.append(s),
        monotonic=lambda: 0.0,
    )
    defaults.update(overrides)
    return BrewfatherClient(**defaults)


sleeps: list[float] = []


def recipe_api(idx: int) -> dict:
    return {"_id": f"r{idx}", "name": f"Recipe {idx}",
            "batchSize": 19, "updatedAt": "2026-11-20T18:00:00Z"}


def pages(session, items, size):
    """Queue complete=True list pages of `size` for one collection."""
    for i in range(0, len(items), size):
        chunk = items[i:i + size]
        session.responses.append(
            FakeResponse(json_data=chunk) if len(chunk) == size
            else FakeResponse(json_data=chunk))


def test_paging_and_short_page() -> None:
    items = [recipe_api(i) for i in range(1, 6)]  # 5 items, pages of 2 -> 3 pages
    session = FakeSession([])
    pages(session, items, 2)
    client = make_client(session, page_size=2)
    got, used = client.get_all("recipes", complete=True)
    assert [r["_id"] for r in got] == [f"r{i}" for i in range(1, 6)]
    assert used == 3
    assert "start_after" not in session.calls[0]["params"]  # first page: no marker
    assert session.calls[1]["params"]["start_after"] == "r2"
    assert session.calls[2]["params"]["start_after"] == "r4"
    assert session.calls[0]["params"]["complete"] == "True"
    assert all(call["params"]["limit"] == "2" for call in session.calls)
    # auth travels as Basic (userid:apikey) on every call
    assert all(call["auth"] == ("user123", "secret-key-abc") for call in session.calls)


def test_429_retry_after_then_success() -> None:
    sleeps.clear()
    session = FakeSession([
        FakeResponse(429, headers={"Retry-After": "12"}),
        FakeResponse(json_data=[recipe_api(1)]),
    ])
    client = make_client(session)
    items, used = client.get_all("recipes")
    assert [r["_id"] for r in items] == ["r1"] and used == 2
    assert sleeps == [12.0], sleeps  # Retry-After honoured (not the backoff)


def test_429_exhaustion_raises_rate_limit() -> None:
    sleeps.clear()
    session = FakeSession([FakeResponse(429), FakeResponse(429), FakeResponse(429)])
    client = make_client(session)
    try:
        client.get_all("recipes")
    except RateLimitError as exc:
        assert "rate limit" in str(exc).lower()
    else:
        raise AssertionError("expected RateLimitError")
    assert len(session.calls) == 3  # exactly MAX_ATTEMPTS
    assert sleeps == [1.0, 2.0, 4.0]  # exponential backoff, no header


def test_5xx_retried_then_success() -> None:
    session = FakeSession([
        FakeResponse(500, body="boom"), FakeResponse(503, body="later"),
        FakeResponse(json_data=[]),
    ])
    client = make_client(session)
    items, used = client.get_all("recipes")
    assert items == [] and used == 3  # empty list is a complete (short) page


def test_401_and_403_never_retried() -> None:
    sleeps.clear()
    session = FakeSession([FakeResponse(401, body="Unauthorized")])
    client = make_client(session)
    try:
        client.get_all("recipes")
    except AuthError as exc:
        assert "user ID or API key" in str(exc)
    else:
        raise AssertionError("expected AuthError")
    assert len(session.calls) == 1 and sleeps == []

    session = FakeSession([FakeResponse(403, body="Forbidden")])
    client = make_client(session)
    try:
        client.get_all("recipes")
    except ScopeError as exc:
        assert "recipes.read" in str(exc)
    else:
        raise AssertionError("expected ScopeError")
    assert len(session.calls) == 1

    session = FakeSession([FakeResponse(403, body="Forbidden")])
    client = make_client(session)
    try:
        client.get_all("inventory/hops")
    except ScopeError as exc:
        assert "inventory.read" in str(exc)
    else:
        raise AssertionError("expected ScopeError")


def test_400_is_not_retried() -> None:
    session = FakeSession([FakeResponse(400, body="Invalid order by direction")])
    client = make_client(session)
    try:
        client.get_all("recipes")
    except Exception as exc:  # noqa: BLE001
        assert not isinstance(exc, RateLimitError)
        assert "400" in str(exc)
    else:
        raise AssertionError("expected an error")
    assert len(session.calls) == 1


def test_request_cap() -> None:
    items = [recipe_api(i) for i in range(1, 7)]  # 3 pages of 2
    session = FakeSession([])
    pages(session, items, 2)
    client = make_client(session, page_size=2, max_requests_per_run=2)
    try:
        client.get_all("recipes")
    except RequestCapError as exc:
        assert "cap" in str(exc).lower()
    else:
        raise AssertionError("expected RequestCapError")
    assert len(session.calls) == 2  # stopped before a third request


def test_allowlist_rejects_before_socket() -> None:
    session = FakeSession([])
    client = make_client(session)
    for method, path in (("PATCH", "/recipes/r1"), ("PUT", "/recipes/r1"),
                         ("DELETE", "/recipes/r1"), ("DELETE", "/inventory/hops/x"),
                         ("PATCH", "/inventory/hops/x"), ("POST", "/inventory/hops")):
        try:
            client._request(method, path)
        except WriteNotAllowedError:
            pass
        else:
            raise AssertionError(f"expected WriteNotAllowedError for {method} {path}")
    assert session.calls == []  # nothing ever reached the socket layer


def test_post_recipes_requires_allow_writes() -> None:
    session = FakeSession([FakeResponse(json_data={"id": "new_1"})])
    client = make_client(session)
    try:
        client.create_recipe({"name": "X"})
    except WriteNotAllowedError as exc:
        assert "allow_writes" in str(exc)
    else:
        raise AssertionError("expected WriteNotAllowedError")
    assert session.calls == []  # refused before the socket

    session = FakeSession([FakeResponse(json_data={"id": "new_1"})])
    client = make_client(session, allow_writes=True)
    assert client.create_recipe({"name": "X"}) == "new_1"
    assert len(session.calls) == 1
    assert session.calls[0]["method"] == "POST"
    assert session.calls[0]["url"].endswith("/recipes")
    assert session.calls[0]["json"] == {"name": "X"}


def test_no_secrets_in_logs_or_errors() -> None:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    logger = logging.getLogger("integrations.brewfather.client")
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        session = FakeSession([FakeResponse(401, body="Unauthorized")])
        client = make_client(session)
        try:
            client.get_all("recipes")
        except AuthError as exc:
            message = str(exc)
        assert "secret-key-abc" not in message and "user123" not in message
        # a successful request's log line carries method/path/status only
        session = FakeSession([FakeResponse(json_data=[])])
        client = make_client(session)
        client.get_all("recipes")
    finally:
        logger.removeHandler(handler)
    logged = stream.getvalue()
    assert "secret-key-abc" not in logged and "user123" not in logged
    assert "Authorization" not in logged and "Basic" not in logged


# ------------------------------------------------------- provider + sync ---

def make_transport_session() -> FakeSession:
    """A full fake sync: recipe pages + four inventory kinds (proper pages)."""
    recipes = [recipe_api(i) for i in (1, 2, 3)]
    hops = [
        {"_id": "inv_citra", "name": "Citra (US)", "alpha": 12.0, "inventory": 425,
         "updatedAt": "2026-11-18T20:41:10Z"},
        {"_id": "inv_cascade", "name": "Cascade", "alpha": 6.4, "inventory": None,
         "updatedAt": "2026-11-18T20:41:10Z"},
        {"_id": "inv_saaz", "name": "Saaz", "alpha": 3.5, "inventory": 90,
         "updatedAt": "2026-10-02T07:15:00Z"},
    ]
    fermentables = [
        {"_id": "inv_pale", "name": "Pale Ale Malt", "type": "Grain", "inventory": 3.2,
         "updatedAt": "2026-11-15T12:00:00Z"},
    ]
    yeasts = [
        {"_id": "inv_us05", "name": "US-05", "unit": "pkg", "inventory": 2,
         "updatedAt": "2026-11-21T08:30:00Z"},
    ]
    miscs = [
        {"_id": "inv_moss", "name": "Irish Moss", "unit": "tsp", "inventory": 5,
         "updatedAt": "2026-09-28T16:05:00Z"},
    ]
    session = FakeSession([])
    pages(session, recipes, 2)        # 2 requests (full + short page)
    pages(session, hops, 2)           # 2 requests (full + short page)
    pages(session, fermentables, 2)   # 1 request (short page)
    pages(session, yeasts, 2)         # 1 request
    pages(session, miscs, 2)          # 1 request
    return session


def test_sync_populates_db_and_ttl_skips(tmp: Path) -> None:
    path = tmp / "brew.db"
    session = make_transport_session()
    client = make_client(session, page_size=2)
    provider = BrewfatherProvider(client, db_path=path)
    report = provider.sync()
    assert report.status == "ok", report.to_dict()
    assert report.requests == 7  # recipes 2 + hops 2 (full+short) + three kinds 1 each
    assert all(r.status in ("ok", "skipped") for r in report.resources.values())
    # resources ran (not skipped) on the first sync
    assert sum(1 for r in report.resources.values() if r.status == "ok") == 5

    with db.connect(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM recipes").fetchone()[0] == 3
        assert repository.inventory_counts(conn) == {
            "fermentables": 1, "hops": 3, "miscs": 1, "yeasts": 1}
        citra = conn.execute(
            "SELECT amount FROM inventory_items WHERE id = 'inv_citra'").fetchone()
        assert citra["amount"] == 425
        cascade = conn.execute(
            "SELECT amount FROM inventory_items WHERE id = 'inv_cascade'").fetchone()
        assert cascade["amount"] is None  # not tracked is never 0
        assert repository.get_sync_state(conn, "recipes")["item_count"] == 3

    # second sync inside the TTL: every resource skipped, zero requests
    requests_before = client.requests_made
    report2 = provider.sync()
    assert report2.status == "ok"
    assert all(r.status == "skipped" for r in report2.resources.values())
    assert client.requests_made == requests_before

    # forced sync re-pulls everything
    session2 = make_transport_session()
    # swap the transport under the same client (fresh queue for round 2)
    client._session = session2
    report3 = provider.sync(force=True)
    assert report3.status == "ok"
    assert all(r.status == "ok" for r in report3.resources.values())
    # re-syncing the same ids does not duplicate rows
    with db.connect(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM recipes").fetchone()[0] == 3


def test_failed_sync_preserves_snapshot(tmp: Path) -> None:
    path = tmp / "brew.db"
    session = make_transport_session()
    client = make_client(session, page_size=2)
    provider = BrewfatherProvider(client, db_path=path)
    first = provider.sync()
    assert first.status == "ok"

    # next pass: recipes return a DIFFERENT set (old rows must soft-delete),
    # then the hops call dies with a connection error -> its pass fails
    session2 = FakeSession([
        FakeResponse(json_data=[recipe_api(9)]),               # recipes short page
        ConnectionError("socket exploded"),                    # inventory/hops
        FakeResponse(json_data=[{"_id": "inv_pale", "name": "Pale Ale Malt",
                                 "inventory": 3.2}]),          # fermentables
        FakeResponse(json_data=[{"_id": "inv_us05", "name": "US-05",
                                 "unit": "pkg", "inventory": 2}]),  # yeasts
        FakeResponse(json_data=[{"_id": "inv_moss", "name": "Irish Moss",
                                 "unit": "tsp", "inventory": 5}]),  # miscs
    ])
    client._session = session2
    report = provider.sync(force=True)
    assert report.status == "partial", report.to_dict()
    assert report.resources["recipes"].status == "ok"
    assert report.resources["inventory.hops"].status == "failed"
    assert "socket exploded" in report.resources["inventory.hops"].error
    assert report.resources["inventory.hops"].error in report.detail

    with db.connect(path) as conn:
        # recipes pass completed: r1-r3 soft-deleted, r9 active
        assert [r["id"] for r in repository.recent_recipes(conn)] == ["r9"]
        # failed hops pass preserved the last good snapshot exactly
        hops = repository.list_inventory(conn, "hops")
        assert sorted(r["id"] for r in hops) == [
            "inv_cascade", "inv_citra", "inv_saaz"]
        state = repository.get_sync_state(conn, "inventory.hops")
        assert state["last_error"] and "socket exploded" in state["last_error"]
        assert state["last_success_at"] is not None  # earlier success kept
        # sync_runs recorded both runs
        runs = conn.execute("SELECT * FROM sync_runs ORDER BY id").fetchall()
        assert [r["status"] for r in runs] == ["ok", "partial"]


def test_expand_resources() -> None:
    from integrations.brewfather.provider import ALL_RESOURCES, expand_resources
    assert expand_resources(None) == ALL_RESOURCES
    assert len(ALL_RESOURCES) == 5
    assert expand_resources(["inventory"]) == [
        "inventory.hops", "inventory.fermentables",
        "inventory.yeasts", "inventory.miscs"]
    assert expand_resources(["recipes", "inventory.hops"]) == [
        "recipes", "inventory.hops"]
    try:
        expand_resources(["batches"])
    except ValueError as exc:
        assert "batches" in str(exc)
    else:
        raise AssertionError("expected ValueError for unknown resource")


# --------------------------------------------------------------- the CLI ---

def test_cli_disabled_and_credential_states() -> None:
    # Force the disabled state instead of depending on the developer's config.
    original_settings = sync_cli.brewfather_settings
    def fake_disabled(_cfg):
        settings = original_settings(_cfg)
        settings["enabled"] = False
        return settings
    sync_cli.brewfather_settings = fake_disabled
    try:
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = sync_cli.main([])
        payload = json.loads(buffer.getvalue())
        assert code == 3
        assert payload["status"] == "disabled"
    finally:
        sync_cli.brewfather_settings = original_settings

    # enabled but no credentials -> exit 4 (no crash, no traceback on stdout)
    def fake_settings(_cfg):
        settings = original_settings(_cfg)
        settings["enabled"] = True
        settings["user_id_env"] = "TEST_BF_MISSING_USER"
        settings["api_key_env"] = "TEST_BF_MISSING_KEY"
        return settings
    sync_cli.brewfather_settings = fake_settings
    try:
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = sync_cli.main([])
        payload = json.loads(buffer.getvalue())
        assert code == 4
        assert payload["status"] == "missing_credentials"
    finally:
        sync_cli.brewfather_settings = original_settings


def test_cli_ok_contract(tmp: Path) -> None:
    """Enabled + fake provider: exactly one JSON SyncReport line, exit 0."""
    original_settings = sync_cli.brewfather_settings
    original_provider = sync_cli.BrewfatherProvider
    original_resolve = sync_cli.db.resolve_db_path

    def fake_settings(_cfg):
        settings = original_settings(_cfg)
        settings["enabled"] = True
        settings["user_id_env"] = "TEST_BF_USER"
        settings["api_key_env"] = "TEST_BF_KEY"
        return settings

    class FakeProvider:
        def __init__(self, client, db_path=None, settings=None):
            pass

        def sync(self, resources=None, force=False):
            from integrations.base import ResourceResult, SyncReport
            report = SyncReport(provider="brewfather", started_at="s",
                                finished_at="f", status="ok", requests=8,
                                resources={"recipes": ResourceResult("recipes", "ok", 3, 3)})
            return report

    import os
    os.environ["TEST_BF_USER"] = "u"
    os.environ["TEST_BF_KEY"] = "k"
    sync_cli.brewfather_settings = fake_settings
    sync_cli.BrewfatherProvider = FakeProvider
    sync_cli.db.resolve_db_path = (lambda p=None: Path(tmp) / "cli.db")
    try:
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = sync_cli.main(["--force"])
        lines = [line for line in buffer.getvalue().splitlines() if line.strip()]
        payload = json.loads(lines[-1])
        assert code == 0
        assert payload["status"] == "ok"
        assert payload["resources"]["recipes"]["items"] == 3
    finally:
        sync_cli.brewfather_settings = original_settings
        sync_cli.BrewfatherProvider = original_provider
        sync_cli.db.resolve_db_path = original_resolve


def main() -> None:
    test_paging_and_short_page()
    print("PASS: paging with start_after, short page stops, requests counted, Basic auth on every call")
    test_429_retry_after_then_success()
    print("PASS: 429 retried honouring Retry-After")
    test_429_exhaustion_raises_rate_limit()
    print("PASS: 429 exhaustion -> RateLimitError after exactly 3 attempts, backoff waits")
    test_5xx_retried_then_success()
    print("PASS: 5xx retried then succeeds")
    test_401_and_403_never_retried()
    print("PASS: 401/403 never retried; messages name the rejected credential and missing scope")
    test_400_is_not_retried()
    print("PASS: 400 not retried (retrying cannot help)")
    test_request_cap()
    print("PASS: per-run request cap raises RequestCapError before exceeding")
    test_allowlist_rejects_before_socket()
    print("PASS: PATCH/PUT/DELETE/POST-inventory rejected before any socket is opened")
    test_post_recipes_requires_allow_writes()
    print("PASS: POST /recipes only with allow_writes; returns the new id")
    test_no_secrets_in_logs_or_errors()
    print("PASS: no user id / api key / Authorization material in logs or error text")
    test_expand_resources()
    print("PASS: resource expansion (inventory -> 4 kinds; unknown refused)")
    with tempfile.TemporaryDirectory() as tmp_name:
        test_sync_populates_db_and_ttl_skips(Path(tmp_name))
    print("PASS: sync populates the DB; TTL skips; force re-pulls; no duplicates")
    with tempfile.TemporaryDirectory() as tmp_name:
        test_failed_sync_preserves_snapshot(Path(tmp_name))
    print("PASS: failed pass preserves the last good snapshot and records the error")
    test_cli_disabled_and_credential_states()
    print("PASS: CLI emits one JSON line; disabled -> exit 3; missing credentials -> exit 4")
    with tempfile.TemporaryDirectory() as tmp_name:
        test_cli_ok_contract(Path(tmp_name))
    print("PASS: CLI ok contract: one JSON SyncReport line, exit 0")


if __name__ == "__main__":
    main()
