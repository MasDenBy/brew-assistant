"""Brewfather REST API v2 client — the app's single HTTP chokepoint.

Write invariant (PERSONAL_DATA_PLAN.md §2.1/§7, enforced in code, not by
convention):
- the only non-GET call allowed anywhere is `POST /recipes`;
- PATCH/PUT/DELETE are rejected before any socket is opened;
- `POST /recipes` additionally requires `allow_writes=True`;
- there is no public generic `request(method, path)` entry point.

Mechanics per plan §7: Basic auth (`userid:apikey`), HTTPS only, 20 s
timeout, paging with `start_after` stopping on a short page, 3 attempts on
429/5xx (honouring `Retry-After`, capped) and never on 401/403, a hard
request cap per run, and no logging of the Authorization header or payloads.
"""
from __future__ import annotations

import logging
import time
from typing import Callable

LOGGER = logging.getLogger("integrations.brewfather.client")

DEFAULT_BASE_URL = "https://api.brewfather.app/v2"
DEFAULT_TIMEOUT_S = 20.0
DEFAULT_PAGE_SIZE = 50
DEFAULT_MAX_REQUESTS_PER_RUN = 60
DEFAULT_MIN_REQUEST_INTERVAL_S = 0.2
MAX_ATTEMPTS = 3
RETRY_AFTER_CAP_S = 60

# The complete set of non-GET (method, path) pairs this app may ever send.
WRITE_ALLOWLIST = {("POST", "/recipes")}

USER_AGENT = "brew-assistant (local, personal use)"


class BrewfatherError(RuntimeError):
    """Base error; the message is safe to show to the user."""


class AuthError(BrewfatherError):
    """401 — the user ID or API key was rejected."""


class ScopeError(BrewfatherError):
    """403 — the key lacks the scope this call needs."""


class RateLimitError(BrewfatherError):
    """429 — still rate-limited after the retry attempts."""


class RequestCapError(BrewfatherError):
    """The per-run request cap was hit mid-paging."""


class WriteNotAllowedError(BrewfatherError):
    """A (method, path) outside the write allowlist, or writes disabled."""


class BrewfatherClient:
    """HTTP chokepoint: allowlist, paging, retries, redaction.

    `session` is injectable for tests (any object with a `request` method
    returning a response-like object). `sleep`/`monotonic` are injectable so
    retry/throttle timing is testable without waiting.
    """

    def __init__(
        self,
        user_id: str,
        api_key: str,
        base_url: str = DEFAULT_BASE_URL,
        allow_writes: bool = False,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        page_size: int = DEFAULT_PAGE_SIZE,
        max_requests_per_run: int = DEFAULT_MAX_REQUESTS_PER_RUN,
        min_request_interval_s: float = DEFAULT_MIN_REQUEST_INTERVAL_S,
        session=None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if not user_id or not api_key:
            raise AuthError(
                "Brewfather user ID or API key is missing "
                "(set them in the environment, never in config.yaml)"
            )
        if not base_url.startswith("https://"):
            raise BrewfatherError("Brewfather requires HTTPS")
        self._allow_writes = allow_writes
        self._timeout_s = timeout_s
        self._page_size = page_size
        self._max_requests_per_run = max_requests_per_run
        self._min_request_interval_s = min_request_interval_s
        self._session = session if session is not None else _make_session()
        self._sleep = sleep
        self._monotonic = monotonic
        self._auth = (user_id, api_key)
        self._base_url = base_url.rstrip("/")
        self._last_request_at: float | None = None
        self.requests_made = 0

    # ---------------------------------------------------------------- get --

    def get_all(self, resource: str, complete: bool = True) -> tuple[list[dict], int]:
        """Page through a collection; returns (items, requests_made).

        `resource` is the URL collection: "recipes" or "inventory/hops".
        Stops on a short page; raises RequestCapError if the per-run cap is
        hit before the pass completes (the caller must treat that pass as
        failed and not soft-delete).
        """
        items: list[dict] = []
        requests_before = self.requests_made
        start_after: str | None = None
        while True:
            self._check_request_cap()
            params: dict = {"limit": str(self._page_size)}
            if complete:
                params["complete"] = "True"
            if start_after is not None:
                params["start_after"] = start_after
            response = self._request("GET", f"/{resource}", params=params)
            page = response.json()
            if not isinstance(page, list):
                raise BrewfatherError(
                    f"unexpected response for GET /{resource}: expected a list"
                )
            items.extend(page)
            if len(page) < self._page_size:
                break
            start_after = page[-1].get("_id")
            if not start_after:
                break
        return items, self.requests_made - requests_before

    # ------------------------------------------------------------- writes --

    def create_recipe(self, payload: dict) -> str:
        """`POST /recipes` — the only write the app can perform (plan §2.1).

        Returns the new recipe's id. Requires allow_writes=True AND a key
        with the recipes.write scope; the caller must have shown the exact
        payload to the user and gotten an explicit confirmation first.
        """
        self._check_allowed("POST", "/recipes")
        if not self._allow_writes:
            raise WriteNotAllowedError(
                "recipe creation is disabled (config integrations.brewfather.allow_writes)"
            )
        response = self._request("POST", "/recipes", json_body=payload)
        body = _parse_json_body(response)
        recipe_id = body.get("id")
        if not recipe_id:
            raise BrewfatherError("create response did not contain a recipe id")
        return recipe_id

    # ------------------------------------------------------------ internals --

    def _check_allowed(self, method: str, path: str) -> None:
        if method == "GET":
            return
        if (method, path) in WRITE_ALLOWLIST:
            return
        # Reject before any socket is opened; there is no code path in the
        # app that can reach Brewfather's update/delete endpoints.
        raise WriteNotAllowedError(
            f"({method}, {path}) is not allowed — the app can only create "
            "recipes (POST /recipes); update and delete do not exist here"
        )

    def _check_request_cap(self) -> None:
        if self.requests_made >= self._max_requests_per_run:
            raise RequestCapError(
                f"request cap reached ({self._max_requests_per_run} per run)"
            )

    def _request(self, method: str, path: str, params: dict | None = None,
                 json_body: dict | None = None):
        self._check_allowed(method, path)
        if method != "GET" and not self._allow_writes:
            raise WriteNotAllowedError(
                "writes are disabled (config integrations.brewfather.allow_writes)"
            )
        url = f"{self._base_url}{path}"
        last_status = last_body = None
        for attempt in range(MAX_ATTEMPTS):
            self._throttle()
            response = self._session.request(
                method, url, params=params, json=json_body,
                auth=self._auth, timeout=self._timeout_s,
            )
            self.requests_made += 1
            self._last_request_at = self._monotonic()
            # Log method/path/status only — never headers or payloads.
            LOGGER.debug("brewfather %s %s -> %s", method, path, response.status_code)
            if response.status_code < 400:
                return response
            last_status = response.status_code
            last_body = _body_snippet(response)
            if last_status in (401, 403):
                break  # never retried: bad key or missing scope won't heal
            if last_status != 429 and last_status < 500:
                break  # client error (400/404): retrying cannot help
            wait_s = self._retry_wait_s(response, attempt)
            LOGGER.debug("brewfather retry %s/%s in %.1fs", attempt + 1, MAX_ATTEMPTS, wait_s)
            self._sleep(wait_s)
        raise _status_error(method, path, last_status, last_body)

    def _throttle(self) -> None:
        if self._min_request_interval_s <= 0 or self._last_request_at is None:
            return
        elapsed = self._monotonic() - self._last_request_at
        remaining = self._min_request_interval_s - elapsed
        if remaining > 0:
            self._sleep(remaining)

    def _retry_wait_s(self, response, attempt: int) -> float:
        retry_after = response.headers.get("Retry-After") if hasattr(response, "headers") else None
        try:
            wait = float(retry_after)
        except (TypeError, ValueError):
            wait = float(2 ** attempt)  # 1s, 2s, 4s
        return min(wait, RETRY_AFTER_CAP_S)


def _make_session():
    import requests  # local import: only this module may touch `requests`

    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT
    session.trust_env = False  # no proxies for a local personal app
    return session


def _body_snippet(response, limit: int = 200) -> str:
    try:
        text = response.text
    except Exception:
        text = ""
    text = (text or "").strip().replace("\n", " ")
    return text[:limit]


def _parse_json_body(response) -> dict:
    try:
        body = response.json()
    except Exception as exc:
        raise BrewfatherError(f"expected a JSON response: {exc}") from exc
    if not isinstance(body, dict):
        raise BrewfatherError("expected a JSON object response")
    return body


def _status_error(method: str, path: str, status: int | None, body: str | None):
    if status == 401:
        return AuthError(
            "Brewfather rejected the user ID or API key (401 Unauthorized)"
        )
    if status == 403:
        scope = _scope_for(method, path)
        needed = f"'{scope}'" if scope else "the required"
        return ScopeError(
            f"the API key lacks the {needed} scope (403 Forbidden)"
        )
    if status == 429:
        return RateLimitError(
            "Brewfather rate limit hit (429) — wait a bit and retry the sync"
        )
    return BrewfatherError(
        f"Brewfather returned {status or 'no status'} for {method} {path}: {body or ''}"
    )


def _scope_for(method: str, path: str) -> str | None:
    if (method, path) == ("POST", "/recipes"):
        return "recipes.write"
    if method == "GET" and path.startswith("/recipes"):
        return "recipes.read"
    if method == "GET" and path.startswith("/inventory/"):
        return "inventory.read"
    return None
