"""Keep a stable account/peer identity apart from the current connector route."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0120_platform_window_identity"
down_revision = "0119_im_chat_phase2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("windows", sa.Column("platform_identity", sa.String(64), nullable=True))
    op.add_column("windows", sa.Column("platform_account_ref", sa.String(128), nullable=True))
    op.add_column("windows", sa.Column("historical_parent_id", sa.String(64), nullable=True))
    op.create_index("uq_windows_platform_identity", "windows", ["platform_identity"], unique=True)
    op.create_index("ix_windows_historical_parent_id", "windows", ["historical_parent_id"])
    op.create_foreign_key("fk_windows_historical_parent", "windows", "windows",
                          ["historical_parent_id"], ["id"], ondelete="SET NULL")


def downgrade() -> None:
    op.drop_constraint("fk_windows_historical_parent", "windows", type_="foreignkey")
    op.drop_index("ix_windows_historical_parent_id", table_name="windows")
    op.drop_index("uq_windows_platform_identity", table_name="windows")
    op.drop_column("windows", "historical_parent_id")
    op.drop_column("windows", "platform_account_ref")
    op.drop_column("windows", "platform_identity")
