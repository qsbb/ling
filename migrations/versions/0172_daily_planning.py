"""Optional next step and the actor's choice for the upcoming night."""

import sqlalchemy as sa
from alembic import op

revision = "0172_daily_planning"
down_revision = "0171_relationship_settings"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("schedule_segments", sa.Column("detail", sa.String(120), nullable=True))
    op.add_column("day_plans", sa.Column("night", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("day_plans", "night")
    op.drop_column("schedule_segments", "detail")
