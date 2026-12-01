"""Track which rollups have written their Redis marker.

Revision ID: 0003_rollup_marker
Revises: 0002_rollups_outbox
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0003_rollup_marker"
down_revision: str | None = "0002_rollups_outbox"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("rollups") as batch:
        batch.add_column(
            sa.Column("marker_written", sa.Boolean(), server_default=sa.false(), nullable=False)
        )


def downgrade() -> None:
    with op.batch_alter_table("rollups") as batch:
        batch.drop_column("marker_written")
