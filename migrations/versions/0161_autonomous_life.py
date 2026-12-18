"""Independent pause for optional autonomous life, with no new scheduler table."""

import sqlalchemy as sa
from alembic import op

revision = "0161_autonomous_life"
down_revision = "0160_agenda_observation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("agenda_observation_controls", sa.Column(
        "autonomous_paused", sa.Boolean(), server_default=sa.false(), nullable=False,
    ))
    op.add_column("agenda_observation_controls", sa.Column(
        "autonomous_epoch", sa.Integer(), server_default="0", nullable=False,
    ))


def downgrade() -> None:
    op.drop_column("agenda_observation_controls", "autonomous_epoch")
    op.drop_column("agenda_observation_controls", "autonomous_paused")
