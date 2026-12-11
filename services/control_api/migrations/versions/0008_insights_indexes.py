"""an index for organization-wide Insights

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-11

Phase 5 (Tenax Insights, SPEC.md sections 10.6 and 14.3) reads what Phases 2 to 4
record; it adds no table. Every Insights query starts from the requests started in
a time window, of one project (``ix_inference_requests_project_id_started_at``,
revision 0007) or of a whole organization, which is this index. Attempts, usage and
cost are reached from there through their existing unique keys.
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "ix_inference_requests_org_id_started_at",
        "inference_requests",
        ["org_id", "started_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_inference_requests_org_id_started_at", table_name="inference_requests")
