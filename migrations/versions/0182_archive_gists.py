"""Keep archive dependencies distinct from conversation message ids."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

revision = "0182_archive_gists"
down_revision = "0181_commitment_clock"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("memory_gists", sa.Column("cues", ARRAY(sa.Text())))
    op.create_index("ix_gist_cues", "memory_gists", ["cues"], postgresql_using="gin")
    op.add_column("memory_gist_batches", sa.Column(
        "import_ids", ARRAY(sa.String(64)), server_default="{}", nullable=False,
    ))
    op.create_index("ix_gist_imports", "memory_gist_batches", ["import_ids"], postgresql_using="gin")
    op.add_column("memory_gist_sweeps", sa.Column("selection", JSONB()))


def downgrade() -> None:
    if op.get_bind().scalar(sa.text(
        "SELECT EXISTS (SELECT 1 FROM memory_gist_batches WHERE cardinality(import_ids) > 0)"
    )):
        raise RuntimeError("旧版本不能核验导入经历的来源，请保留当前结构或恢复升级前备份。")
    op.drop_index("ix_gist_cues", "memory_gists")
    op.drop_column("memory_gists", "cues")
    op.drop_column("memory_gist_sweeps", "selection")
    op.drop_index("ix_gist_imports", "memory_gist_batches")
    op.drop_column("memory_gist_batches", "import_ids")
