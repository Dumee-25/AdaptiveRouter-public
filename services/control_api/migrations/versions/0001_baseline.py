"""baseline

Revision ID: 0001
Revises:
Create Date: 2026-10-12

The baseline is intentionally empty. It makes the migration toolchain real
(``alembic_version`` is created and the head is tracked) without creating the
product tables from SPEC.md section 12, which arrive with the phases that use
them.
"""

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Nothing to create yet."""


def downgrade() -> None:
    """Nothing to drop."""
