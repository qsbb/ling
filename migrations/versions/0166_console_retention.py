"""Index the three disjoint console retention sets by cursor."""

import sqlalchemy as sa
from alembic import op

revision = "0166_console_retention"
down_revision = "0165_media_vision_retry"
branch_labels = None
depends_on = None

_GROUPS = {
    "group": "diag_group IS NOT NULL",
    "operation": "diag_group IS NULL AND diag_operation IS NOT NULL",
    "service": "diag_group IS NULL AND diag_operation IS NULL",
}


def upgrade() -> None:
    for name, condition in _GROUPS.items():
        op.create_index(f"ix_console_retention_{name}", "console_events", ["cursor"],
                        postgresql_where=sa.text(condition))


def downgrade() -> None:
    for name in _GROUPS:
        op.drop_index(f"ix_console_retention_{name}", table_name="console_events")
