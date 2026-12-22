"""Roles and what they may do (SPEC.md section 13.1).

All of this is enforced on the server; hiding a button is not authorization.
Roles are per organization: a person can be an owner of one and a viewer of
another, and which one applies to a request is decided by the resource it names,
never by a header or field the caller supplies.

A gateway API key is not a role here. It can invoke inference and nothing else,
and it cannot authenticate to this API at all.
"""

from collections.abc import Mapping
from enum import StrEnum


class Role(StrEnum):
    OWNER = "owner"
    ADMIN = "admin"
    ENGINEER = "engineer"
    ANALYST = "analyst"
    VIEWER = "viewer"


class Permission(StrEnum):
    ORG_READ = "org.read"
    ORG_MANAGE = "org.manage"
    MEMBERS_READ = "members.read"
    MEMBERS_MANAGE = "members.manage"
    PROJECTS_READ = "projects.read"
    PROJECTS_CREATE = "projects.create"
    PROVIDERS_READ = "providers.read"
    PROVIDERS_MANAGE = "providers.manage"
    DEPLOYMENTS_READ = "deployments.read"
    DEPLOYMENTS_MANAGE = "deployments.manage"
    ALIASES_MANAGE = "aliases.manage"
    KEYS_READ = "keys.read"
    KEYS_CREATE = "keys.create"
    KEYS_REVOKE = "keys.revoke"
    POLICIES_READ = "policies.read"
    POLICIES_VALIDATE = "policies.validate"
    POLICIES_PUBLISH = "policies.publish"
    AUDIT_READ = "audit.read"
    # Phase 4: spend and limits.
    BUDGETS_READ = "budgets.read"
    BUDGETS_MANAGE = "budgets.manage"
    LIMITS_MANAGE = "limits.manage"
    # Phase 5: Insights. Traffic, latency and reliability aggregates; spend (cost and
    # tokens); and per-request traces (decision, attempts, cost). A trace names the
    # key that made the request only to those who also hold keys.read.
    INSIGHTS_READ = "insights.read"
    SPEND_READ = "spend.read"
    TRACES_READ = "traces.read"
    # Phase 6: Tenax Lab. Reading benchmark reports and evaluation results; running
    # simulations, replays and the playground; running billable live benchmarks; and
    # managing evaluation sets and the runs whose results change what a quality gate
    # admits (ADR 0030, 0031).
    LAB_READ = "lab.read"
    LAB_RUN = "lab.run"
    LAB_RUN_LIVE = "lab.run_live"
    EVALUATIONS_MANAGE = "evaluations.manage"
    # Phase 8: approving extra, billed calls that send copies of application requests to
    # the model a shadow policy chooses (ADR 0048).
    SHADOW_RUN_LIVE = "shadow.run_live"


_P = Permission

ROLE_PERMISSIONS: Mapping[Role, frozenset[Permission]] = {
    # Manage the organization, its team and every project's policies and secrets.
    Role.OWNER: frozenset(Permission),
    # Everything except the organization itself.
    Role.ADMIN: frozenset(Permission) - {_P.ORG_MANAGE},
    # Reads, creates scoped keys and tries policies; cannot change providers,
    # publish policies, revoke keys, or change budgets and limits ("cannot loosen
    # security policy"). In Lab: simulations, replays and the playground, but not
    # billable benchmarks or the evaluation results that quality gates act on; nor may
    # they approve live shadow calls.
    Role.ENGINEER: frozenset(
        {
            _P.ORG_READ,
            _P.MEMBERS_READ,
            _P.PROJECTS_READ,
            _P.PROVIDERS_READ,
            _P.DEPLOYMENTS_READ,
            _P.KEYS_READ,
            _P.KEYS_CREATE,
            _P.POLICIES_READ,
            _P.POLICIES_VALIDATE,
            _P.BUDGETS_READ,
            _P.INSIGHTS_READ,
            _P.SPEND_READ,
            _P.TRACES_READ,
            _P.LAB_READ,
            _P.LAB_RUN,
        }
    ),
    # Reads spend, performance and traces, so budgets too; changes nothing. Without
    # keys.read a trace does not say which key made the request ("limited sensitive
    # trace metadata", SPEC.md 13.1).
    Role.ANALYST: frozenset(
        {
            _P.ORG_READ,
            _P.PROJECTS_READ,
            _P.DEPLOYMENTS_READ,
            _P.POLICIES_READ,
            _P.BUDGETS_READ,
            _P.INSIGHTS_READ,
            _P.SPEND_READ,
            _P.TRACES_READ,
            _P.LAB_READ,
        }
    ),
    # Non-sensitive dashboards only: traffic, latency and errors, not spend or traces.
    Role.VIEWER: frozenset({_P.ORG_READ, _P.PROJECTS_READ, _P.DEPLOYMENTS_READ, _P.INSIGHTS_READ}),
}

# Roles an administrator (not an owner) may grant, change or remove.
_ADMIN_MAY_MANAGE = frozenset({Role.ENGINEER, Role.ANALYST, Role.VIEWER})


def can(role: Role, permission: Permission) -> bool:
    return permission in ROLE_PERMISSIONS[role]


def may_assign(actor: Role, *, current: Role | None, new: Role) -> bool:
    """Whether ``actor`` may give someone ``new``, replacing ``current`` if they have a role.

    Owners may assign any role. Administrators may only manage people below
    them, so an administrator cannot promote themselves or a peer, nor touch an
    owner: "subject to owner constraints".
    """
    if not can(actor, Permission.MEMBERS_MANAGE):
        return False
    if actor is Role.OWNER:
        return True
    if actor is Role.ADMIN:
        return new in _ADMIN_MAY_MANAGE and (current is None or current in _ADMIN_MAY_MANAGE)
    return False


def may_remove(actor: Role, *, target: Role) -> bool:
    if not can(actor, Permission.MEMBERS_MANAGE):
        return False
    if actor is Role.OWNER:
        return True
    return actor is Role.ADMIN and target in _ADMIN_MAY_MANAGE
