"""Keep only the source versions needed to verify earlier private plans."""
import sqlalchemy as sa
from alembic import op

revision = "0197_motive_proofs"
down_revision = "0196_group_transfer"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("life_motives", sa.Column("prior_sources", sa.JSON(), nullable=True))


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT FROM life_motives WHERE prior_sources IS NOT NULL)")):
        raise RuntimeError("日程仍保留旧牵挂的来源版本，请使用备份恢复，避免丢失核验依据。")
    op.drop_column("life_motives", "prior_sources")
