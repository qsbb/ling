"""Keep the latest worker probe for each actor and declared assistant."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0153_work_probes"
down_revision = "0152_work_knowledge"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "work_runner_probes",
        sa.Column("actor_id", sa.String(64), primary_key=True),
        sa.Column("name", sa.String(32), primary_key=True),
        sa.Column("probe_id", sa.String(64), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("request_key", sa.String(64), nullable=False),
        sa.Column("binding", sa.String(64), nullable=False),
        sa.Column("state", sa.String(32), nullable=False),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("result", postgresql.JSONB(), nullable=False),
    )


def downgrade() -> None:
    # Probe observations are disposable. They grant no right to execute or export.
    op.drop_table("work_runner_probes")
