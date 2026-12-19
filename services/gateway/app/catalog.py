"""The catalog a request is routed within: one project's aliases and what is known of each.

It is built from the database (``app/routing/catalog_store``), because it is per
project and changes while the gateway runs: an administrator adds a deployment,
disables one or rotates a credential, and requests see it within
``CATALOG_CACHE_SECONDS`` (ADR 0043), with no restart. One catalog may serve several
requests at once, so it is immutable.

Each entry is a project alias, resolved to its primary usable deployment, in two
forms: a ``Deployment`` (how to call it) and a ``Candidate`` (what the router may
assume about it). Credentials are never here in the clear.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from uuid import UUID

from adaptive_router import Candidate

from app.providers.base import Deployment


@dataclass(frozen=True, slots=True)
class Governance:
    """What admission and metering need to know of an alias's deployment (Phase 4)."""

    # Calls in flight at once; None means the gateway's default ceiling.
    max_concurrency: int | None = None
    # The provider's request rate cap for this deployment, if known.
    rate_limit_rpm: int | None = None
    # The rate card version cost is calculated with.
    rate_card_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class Catalog:
    deployments: tuple[Deployment, ...] = ()
    # What the router sees of each alias. Built from the same rows as ``deployments``.
    candidates: Mapping[str, Candidate] = field(default_factory=dict)
    # Capacity and pricing references per alias. An alias missing here has defaults.
    governance: Mapping[str, Governance] = field(default_factory=dict)

    def governance_of(self, alias: str) -> Governance:
        return self.governance.get(alias, Governance())

    def get(self, alias: str) -> Deployment | None:
        for deployment in self.deployments:
            if deployment.alias == alias:
                return deployment
        return None
