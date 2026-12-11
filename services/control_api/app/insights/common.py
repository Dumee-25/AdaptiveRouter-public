"""Pieces every Insights query shares: scope, time windows, buckets, percentiles, names."""

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.connect import money
from app.errors import ApiError, ErrorCode, not_found
from app.identity.deps import AuthContext, authorize_org
from app.identity.rbac import Permission, Role, can
from app.insights.schemas import (
    DeploymentRef,
    KeyRef,
    LatencyStat,
    PolicyRef,
    ProjectRef,
)
from app.models import (
    Deployment,
    InferenceRequest,
    Project,
    RoutingPolicy,
    RoutingPolicyVersion,
    VirtualApiKey,
)

# SPEC.md 11.2: bounded date-range queries.
DEFAULT_WINDOW = timedelta(hours=24)
MAX_WINDOW = timedelta(days=31)
# Hourly points only up to a week (168 of them); longer windows are daily.
MAX_HOURLY_WINDOW = timedelta(days=7)

Bucket = Literal["hour", "day"]
EIGHT_PLACES = Decimal("0.00000001")


def utc(value: datetime) -> datetime:
    """Everything is stored in UTC; SQLite hands datetimes back without a zone."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def invalid(message: str) -> ApiError:
    return ApiError(ErrorCode.INVALID_REQUEST, f"Invalid request. {message}")


def as_money(value: object) -> Decimal:
    """A sum from the database as a Decimal of the ledger's precision (8 places).

    PostgreSQL returns NUMERIC sums exactly; SQLite (the tests) returns floats, which
    are rounded back to the column's scale rather than shown with binary noise.
    """
    if value is None:
        return Decimal(0)
    return Decimal(str(value)).quantize(EIGHT_PLACES)


def money_of(value: object) -> str:
    """A sum from the database as the API shows money: a decimal string."""
    return money(as_money(value))


# --- scope ----------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Scope:
    """An organization the caller belongs to, optionally one of its projects."""

    org_id: UUID
    project_id: UUID | None
    role: Role

    def may(self, permission: Permission) -> bool:
        return can(self.role, permission)


def authorize_scope(
    db: Session, auth: AuthContext, org_id: UUID, project_id: UUID | None, permission: Permission
) -> Scope:
    """Membership of the organization (else 404), the permission (else 403), and a
    project filter that is one of the organization's projects (else 404)."""
    role = authorize_org(db, auth, org_id, permission)
    if project_id is not None:
        project = db.get(Project, project_id)
        if project is None or project.org_id != org_id:
            raise not_found("project")
    return Scope(org_id=org_id, project_id=project_id, role=role)


# --- time -----------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Window:
    """``[since, until)`` in UTC."""

    since: datetime
    until: datetime

    @classmethod
    def parse(cls, since: datetime | None, until: datetime | None, now: datetime) -> "Window":
        end = utc(until) if until is not None else utc(now)
        start = utc(since) if since is not None else end - DEFAULT_WINDOW
        if start >= end:
            raise invalid("since: must be earlier than until")
        if end - start > MAX_WINDOW:
            raise invalid("since: a window is at most 31 days")
        return cls(since=start, until=end)

    def default_bucket(self) -> Bucket:
        return "hour" if self.until - self.since <= timedelta(hours=48) else "day"

    def check_bucket(self, bucket: Bucket) -> Bucket:
        if bucket == "hour" and self.until - self.since > MAX_HOURLY_WINDOW:
            raise invalid("bucket: hourly buckets need a window of at most 7 days")
        return bucket

    def buckets(self, bucket: Bucket) -> Iterator[datetime]:
        """Every bucket start that overlaps the window, empty ones included."""
        step = timedelta(hours=1) if bucket == "hour" else timedelta(days=1)
        current = floor(self.since, bucket)
        while current < self.until:
            yield current
            current += step


def floor(moment: datetime, bucket: Bucket) -> datetime:
    moment = utc(moment)
    if bucket == "hour":
        return moment.replace(minute=0, second=0, microsecond=0)
    return moment.replace(hour=0, minute=0, second=0, microsecond=0)


def bucket_start(db: Session, column: Any, bucket: Bucket) -> sa.ColumnElement[Any]:
    """The UTC hour or day a timestamp falls in, in SQL.

    PostgreSQL truncates the timestamp converted to UTC (never the session's zone);
    SQLite, which stores UTC text, formats it. ``bucket_value`` reads either back.
    """
    # Literals, not bound parameters: the same expression appears in SELECT and GROUP BY,
    # and PostgreSQL only matches them when their text is identical. ``bucket`` is one
    # of two fixed words, never caller text.
    if bucket not in ("hour", "day"):
        raise ValueError("bucket must be hour or day")
    if db.get_bind().dialect.name == "postgresql":
        return sa.func.date_trunc(
            sa.literal_column(f"'{bucket}'"),
            sa.func.timezone(sa.literal_column("'UTC'"), column),
        )
    pattern = "%Y-%m-%d %H:00:00" if bucket == "hour" else "%Y-%m-%d 00:00:00"
    return sa.func.strftime(sa.literal_column(f"'{pattern}'"), column)


def bucket_value(raw: object) -> datetime:
    if isinstance(raw, datetime):
        return utc(raw)
    if isinstance(raw, str):
        return utc(datetime.fromisoformat(raw))
    raise TypeError(f"not a bucket start: {type(raw).__name__}")


def request_filters(scope: Scope, window: Window) -> list[sa.ColumnElement[bool]]:
    """The requests a view counts: the scope's, started inside the window."""
    r = InferenceRequest
    where: list[sa.ColumnElement[bool]] = [
        r.org_id == scope.org_id,
        r.started_at >= window.since,
        r.started_at < window.until,
    ]
    if scope.project_id is not None:
        where.append(r.project_id == scope.project_id)
    return where


# --- percentiles ----------------------------------------------------------------------------

PERCENTS = (50, 95)


@dataclass(frozen=True, slots=True)
class Distribution:
    samples: int
    p50: int | None
    p95: int | None


EMPTY = Distribution(samples=0, p50=None, p95=None)


def percentiles(db: Session, rows: sa.Select[Any]) -> dict[tuple[Any, ...], Distribution]:
    """Exact nearest-rank p50 and p95 of the last column, for each combination of the
    others, from a select of (key..., value) whose value is never null.

    The rank of percentile p over n values is ceil(p * n / 100), written as integer
    arithmetic so it runs the same on PostgreSQL and SQLite: rows are numbered in
    order within each key and only the rows at those ranks come back. Every value
    counts; nothing is sampled or interpolated. With no key column the result has
    one entry, under ``()``.
    """
    base = rows.subquery()
    columns = list(base.c)
    keys, value = columns[:-1], columns[-1]
    partition = keys or None
    ranked = sa.select(
        *keys,
        value.label("v"),
        sa.func.row_number().over(partition_by=partition, order_by=value).label("rn"),
        sa.func.count().over(partition_by=partition).label("n"),
    ).subquery()
    rank, count = ranked.c.rn, ranked.c.n
    wanted = sa.or_(*[rank == (p * count + 99) // 100 for p in PERCENTS])
    found: dict[tuple[Any, ...], dict[str, int]] = {}
    for row in db.execute(sa.select(ranked).where(wanted)):
        *key, v, rn, n = row
        entry = found.setdefault(tuple(key), {"samples": int(n)})
        for p in PERCENTS:
            if int(rn) == (p * int(n) + 99) // 100:
                entry[f"p{p}"] = int(v)
    return {
        key: Distribution(samples=entry["samples"], p50=entry.get("p50"), p95=entry.get("p95"))
        for key, entry in found.items()
    }


# --- names ----------------------------------------------------------------------------------
#
# Records keep identifiers, not names: a request outlives a renamed or deleted key,
# deployment or policy. Names are looked up when shown, always within the organization.


def _present(ids: Iterable[UUID | None]) -> set[UUID]:
    return {value for value in ids if value is not None}


def project_names(db: Session, org_id: UUID, ids: Iterable[UUID | None]) -> dict[UUID, str]:
    wanted = _present(ids)
    if not wanted:
        return {}
    rows = db.execute(
        sa.select(Project.id, Project.name).where(Project.id.in_(wanted), Project.org_id == org_id)
    )
    return {row.id: row.name for row in rows}


@dataclass(frozen=True, slots=True)
class DeploymentName:
    name: str
    model_id: str


def deployment_names(
    db: Session, org_id: UUID, ids: Iterable[UUID | None]
) -> dict[UUID, DeploymentName]:
    wanted = _present(ids)
    if not wanted:
        return {}
    rows = db.execute(
        sa.select(Deployment.id, Deployment.name, Deployment.model_id).where(
            Deployment.id.in_(wanted), Deployment.org_id == org_id
        )
    )
    return {row.id: DeploymentName(name=row.name, model_id=row.model_id) for row in rows}


@dataclass(frozen=True, slots=True)
class KeyName:
    name: str
    prefix: str


def key_names(db: Session, org_id: UUID, ids: Iterable[UUID | None]) -> dict[UUID, KeyName]:
    wanted = _present(ids)
    if not wanted:
        return {}
    rows = db.execute(
        sa.select(VirtualApiKey.id, VirtualApiKey.name, VirtualApiKey.key_prefix).where(
            VirtualApiKey.id.in_(wanted), VirtualApiKey.org_id == org_id
        )
    )
    return {row.id: KeyName(name=row.name, prefix=row.key_prefix) for row in rows}


@dataclass(frozen=True, slots=True)
class PolicyVersionName:
    name: str
    version: int


def policy_versions(
    db: Session, org_id: UUID, ids: Iterable[UUID | None]
) -> dict[UUID, PolicyVersionName]:
    wanted = _present(ids)
    if not wanted:
        return {}
    v, p = RoutingPolicyVersion, RoutingPolicy
    rows = db.execute(
        sa.select(v.id, p.name, v.version)
        .join(p, p.id == v.policy_id)
        .where(v.id.in_(wanted), v.org_id == org_id)
    )
    return {row.id: PolicyVersionName(name=row.name, version=row.version) for row in rows}


def chunks(values: list[Any], size: int = 500) -> Iterator[list[Any]]:
    for start in range(0, len(values), size):
        yield values[start : start + size]


# --- shaping --------------------------------------------------------------------------------


def percent(part: int, whole: int) -> str | None:
    """part / whole as a percentage with one decimal, or None when whole is zero."""
    if whole <= 0:
        return None
    return str((Decimal(part) * 100 / Decimal(whole)).quantize(Decimal("0.1")))


def latency_stat(distribution: Distribution | None) -> LatencyStat:
    found = distribution or EMPTY
    return LatencyStat(samples=found.samples, p50_ms=found.p50, p95_ms=found.p95)


def project_ref(names: dict[UUID, str], project_id: UUID) -> ProjectRef:
    return ProjectRef(id=project_id, name=names.get(project_id))


def deployment_ref(
    names: dict[UUID, DeploymentName], deployment_id: UUID | None
) -> DeploymentRef | None:
    if deployment_id is None:
        return None
    found = names.get(deployment_id)
    return DeploymentRef(
        id=deployment_id,
        name=None if found is None else found.name,
        model_id=None if found is None else found.model_id,
    )


def key_ref(names: dict[UUID, KeyName], key_id: UUID | None) -> KeyRef | None:
    if key_id is None:
        return None
    found = names.get(key_id)
    return KeyRef(
        id=key_id,
        name=None if found is None else found.name,
        prefix=None if found is None else found.prefix,
    )


def policy_ref(names: dict[UUID, PolicyVersionName], version_id: UUID | None) -> PolicyRef | None:
    if version_id is None:
        return None
    found = names.get(version_id)
    return PolicyRef(
        id=version_id,
        name=None if found is None else found.name,
        version=None if found is None else found.version,
    )
