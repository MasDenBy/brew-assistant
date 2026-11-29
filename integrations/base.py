"""Provider contract for brewing-data services (PERSONAL_DATA_PLAN.md §7).

Thin on purpose: one real adapter (Brewfather) before a second one exists.
The contract deliberately has NO update_recipe / delete_recipe /
adjust_inventory operations — the app's write invariant (plan §2.1: create
is the only write, and the UI performs it) is structural, not a convention.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field


@dataclass
class ResourceResult:
    """Outcome of one resource's sync pass (or its TTL skip)."""

    resource: str
    status: str  # ok | skipped | failed
    items: int = 0
    requests: int = 0
    error: str | None = None


@dataclass
class SyncReport:
    """Result of one provider.sync() call; JSON-serializable via to_dict()."""

    provider: str
    started_at: str
    finished_at: str
    status: str  # ok | partial | failed
    requests: int = 0
    resources: dict[str, ResourceResult] = field(default_factory=dict)
    detail: str | None = None

    def to_dict(self) -> dict:
        return {
            "provider": self.provider,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "status": self.status,
            "requests": self.requests,
            "detail": self.detail,
            "resources": {
                name: {
                    "status": res.status,
                    "items": res.items,
                    "requests": res.requests,
                    "error": res.error,
                }
                for name, res in self.resources.items()
            },
        }


class BrewingDataProvider(ABC):
    """One adapter per service; a second service is an adapter, not a rewrite."""

    id: str
    capabilities: set[str]  # read_recipes | read_inventory | create_recipe

    @abstractmethod
    def sync(self, resources: list[str] | None = None, force: bool = False) -> SyncReport:
        """Pull the requested resources into the local store."""

    def create_recipe(self, spec: dict) -> str:
        """Create one new remote recipe from a validated draft (W6).

        Returns the new remote id. Deliberately the ONLY write in the whole
        contract; the base implementation exists so subclasses cannot forget
        to gate it, and raises unless overridden.
        """
        raise NotImplementedError(f"{self.id} does not implement create_recipe")
