"""Keep historical values while retiring the simulated energy meter."""

import sqlalchemy as sa
from alembic import op

revision = "0198_retire_energy"
down_revision = "0197_motive_proofs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("presence_states", "energy", existing_type=sa.Integer(), nullable=True, server_default=None)


def downgrade() -> None:
    # The old writer requires a non-null value. Preserve every historical value.
    op.execute("UPDATE presence_states SET energy = 70 WHERE energy IS NULL")
    op.alter_column("presence_states", "energy", existing_type=sa.Integer(), nullable=False, server_default="70")
