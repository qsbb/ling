"""Keep observed activity clues and the actual foreground separately from work progress."""
import sqlalchemy as sa
from alembic import op

revision = "0123_activity_attention"
down_revision = "0122_activity_notice"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("activities", sa.Column("attention", sa.JSON(), nullable=True))
    op.add_column("desktop_tasks", sa.Column("activity_id", sa.String(64), nullable=True))
    op.create_unique_constraint("uq_desktop_tasks_activity_id", "desktop_tasks", ["activity_id"])
    op.create_table(
        "activity_foregrounds",
        sa.Column("actor_id", sa.String(64), primary_key=True),
        sa.Column("target_ref", sa.String(160), nullable=False),
        sa.Column("receipt_ref", sa.String(240), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade():
    op.drop_constraint("uq_desktop_tasks_activity_id", "desktop_tasks", type_="unique")
    op.drop_column("desktop_tasks", "activity_id")
    op.drop_table("activity_foregrounds")
    op.drop_column("activities", "attention")
