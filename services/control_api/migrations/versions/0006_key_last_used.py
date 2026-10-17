"""when a virtual API key was last accepted

Revision ID: 0006
Revises: 0005
Create Date: 2026-10-13

Phase 3: the key list shows when each key was last used, so an unused key can be
spotted and revoked. The gateway writes the column off the request path, at most
about once a minute per key, so it is approximate by design and never a reason
for a request to wait.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "virtual_api_keys",
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("virtual_api_keys", "last_used_at")
