"""Keep platform session opens separate from the console user's read cursor."""

import sqlalchemy as sa
from alembic import op

revision = "0142_actor_read_sequence"
down_revision = "0141_solitude"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Historical last_read_sequence may have been written by a console viewer.
    op.add_column("windows", sa.Column("actor_read_sequence", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("windows", "actor_read_sequence")
