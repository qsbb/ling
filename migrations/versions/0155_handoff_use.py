"""Keep the original handoff deadline while reserving a one-time group publication."""

import sqlalchemy as sa
from alembic import op

revision = "0155_handoff_use"
down_revision = "0154_gist_visibility"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("handoff_capsules", sa.Column("delivery_until", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    # Claimed excerpts already have an expired discovery deadline.
    op.drop_column("handoff_capsules", "delivery_until")
