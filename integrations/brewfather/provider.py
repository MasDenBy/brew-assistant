"""Brewfather sync orchestration: TTL, per-resource transactions, soft delete.

Serving stays local: chat reads SQLite; the network is touched only by an
explicit sync (UI button / CLI), never mid-answer (plan §5.1, §18.4).

- Logical resources: `recipes`, `inventory.hops`, `inventory.fermentables`,
  `inventory.yeasts`, `inventory.miscs`; `sync(["inventory"])` expands to the
  four kinds (plan §3.7).
- A resource pass is one transaction: upserts + soft-delete of rows absent
  from the response + its sync_state update. A failed pass rolls back
  completely — the last good snapshot stays answerable (plan §6).
- TTL: a resource synced within `ttl_minutes` is skipped unless `force`
  (the UI "Sync now" forces).
"""
from __future__ import annotations

from datetime import datetime, timezone

from integrations.base import BrewingDataProvider, ResourceResult, SyncReport
from integrations.brewfather import mapper
from personal import db, repository

INVENTORY_KINDS = ("hops", "fermentables", "yeasts", "miscs")
ALL_RESOURCES = ["recipes", *[f"inventory.{kind}" for kind in INVENTORY_KINDS]]


def expand_resources(resources: list[str] | None = None) -> list[str]:
    """`["inventory"]` -> the four kinds; None -> every resource."""
    if not resources:
        return list(ALL_RESOURCES)
    out: list[str] = []
    for name in resources:
        if name == "inventory":
            out.extend(f"inventory.{kind}" for kind in INVENTORY_KINDS)
        elif name in ALL_RESOURCES:
            out.append(name)
        else:
            raise ValueError(
                f"unknown resource {name!r}; known: recipes, inventory, "
                + ", ".join(ALL_RESOURCES)
            )
    return out


def overall_status(results: dict[str, ResourceResult]) -> str:
    statuses = [r.status for r in results.values()]
    if not statuses or all(s in ("ok", "skipped") for s in statuses):
        return "ok"
    if any(s in ("ok", "skipped") for s in statuses):
        return "partial"
    return "failed"


class BrewfatherProvider(BrewingDataProvider):
    id = "brewfather"
    capabilities = {"read_recipes", "read_inventory"}  # create_recipe joins in W6

    def __init__(self, client, db_path=None, settings: dict | None = None) -> None:
        self._client = client
        self._db_path = db_path
        sync = (settings or {}).get("sync") or {}
        self._ttl_minutes = float(sync.get("ttl_minutes", 60))

    def sync(self, resources: list[str] | None = None,
             force: bool = False) -> SyncReport:
        started_at = repository.utcnow()
        db.init_db_file(self._db_path)  # setup path: first sync creates the store
        requests_before = self._client.requests_made
        results: dict[str, ResourceResult] = {}
        for resource in expand_resources(resources):
            if not force and self._is_fresh(resource):
                results[resource] = ResourceResult(resource, "skipped")
                continue
            before = self._client.requests_made
            try:
                count = self._sync_resource(resource)
            except Exception as exc:  # noqa: BLE001 — one bad resource must not kill the rest
                error = f"{type(exc).__name__}: {exc}"
                self._record_failure(resource, error)
                results[resource] = ResourceResult(
                    resource, "failed",
                    requests=self._client.requests_made - before, error=error,
                )
            else:
                results[resource] = ResourceResult(
                    resource, "ok", items=count,
                    requests=self._client.requests_made - before,
                )
        failures = [
            f"{name}: {res.error}"
            for name, res in results.items() if res.status == "failed"
        ]
        detail = "; ".join(failures) or None
        report = SyncReport(
            provider=self.id, started_at=started_at,
            finished_at=repository.utcnow(),
            status=overall_status(results),
            requests=self._client.requests_made - requests_before,
            resources=results, detail=detail,
        )
        self._record_run(report)
        return report

    def create_recipe(self, spec: dict) -> str:
        """W6: preview + confirm + audit live in the UI; this is the POST."""
        return self._client.create_recipe(spec)

    # ------------------------------------------------------------ internals --

    def _is_fresh(self, resource: str) -> bool:
        try:
            with db.connect(self._db_path) as conn:
                state = repository.get_sync_state(conn, resource)
        except FileNotFoundError:
            return False
        if state is None or not state["last_success_at"]:
            return False
        try:
            last = datetime.fromisoformat(state["last_success_at"])
        except ValueError:
            return False
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        age_minutes = (datetime.now(timezone.utc) - last).total_seconds() / 60
        return age_minutes < self._ttl_minutes

    def _sync_resource(self, resource: str) -> int:
        if resource == "recipes":
            items, _ = self._client.get_all("recipes", complete=True)
            rows = [mapper.recipe_row(item) for item in items]
            with db.connect(self._db_path) as conn:
                for row in rows:
                    repository.upsert_recipe(conn, row)
                repository.soft_delete_absent_recipes(
                    conn, [row["id"] for row in rows])
                repository.set_sync_state(
                    conn, resource, success=True, item_count=len(rows))
            return len(rows)
        kind = resource.split(".", 1)[1]
        items, _ = self._client.get_all(f"inventory/{kind}", complete=True)
        rows = mapper.inventory_rows(items, kind)
        with db.connect(self._db_path) as conn:
            repository.upsert_inventory_items(conn, kind, rows)
            repository.soft_delete_absent_inventory(
                conn, kind, [row["id"] for row in rows])
            repository.set_sync_state(
                conn, resource, success=True, item_count=len(rows))
        return len(rows)

    def _record_failure(self, resource: str, error: str) -> None:
        """Record the failure in its own transaction; the snapshot is kept."""
        try:
            with db.connect(self._db_path) as conn:
                repository.set_sync_state(
                    conn, resource, success=False, last_error=error)
        except Exception:  # noqa: BLE001 — bookkeeping must never mask the sync error
            pass

    def _record_run(self, report: SyncReport) -> None:
        try:
            with db.connect(self._db_path) as conn:
                repository.record_sync_run(
                    conn, started_at=report.started_at,
                    finished_at=report.finished_at, status=report.status,
                    requests=report.requests, detail=report.detail)
        except Exception:  # noqa: BLE001
            pass
