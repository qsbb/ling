"""Add optional, separately authorized practice checkpoints."""

import sqlalchemy as sa
from alembic import op

revision = "0176_study"
down_revision = "0174_computer_use"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("private_practices", sa.Column("study", sa.JSON(), nullable=True))


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text("SELECT EXISTS (SELECT 1 FROM private_practices WHERE study IS NOT NULL)")
    ):
        raise RuntimeError("仍有自主研习记录。请保留该列，避免丢失原有授权范围和核对结果。")
    op.drop_column("private_practices", "study")
