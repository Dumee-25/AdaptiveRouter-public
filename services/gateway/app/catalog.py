"""The catalog a request is routed within: one project's aliases and what is known of each.

It is built from the database for every request (``app/routing/catalog_store``),
because it is per project and changes while the gateway runs: an administrator
adds a deployment, disables one or rotates a credential, and the next request
sees it, with no restart.

Each entry is a project alias, resolved to its primary usable deployment, in two
forms: a ``Deployment`` (how to call it) and a ``Candidate`` (what the router may
assume about it). Credentials are never here in the clear.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field

from adaptive_router import Candidate

from app.providers.base import Deployment


@dataclass(frozen=True, slots=True)
class Catalog:
    deployments: tuple[Deployment, ...] = ()
    # What the router sees of each alias. Built from the same rows as ``deployments``.
    candidates: Mapping[str, Candidate] = field(default_factory=dict)

    def get(self, alias: str) -> Deployment | None:
        for deployment in self.deployments:
            if deployment.alias == alias:
                return deployment
        return None
