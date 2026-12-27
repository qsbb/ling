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
    # Wait for in-flight writes before testing compatibility. A pre-import
    # worker would otherwise resume an imports-only sweep as a chat scan.
    db = op.get_bind()
    db.execute(sa.text("LOCK TABLE memory_gist_sweeps, memory_gist_batches IN ACCESS EXCLUSIVE MODE"))
    db.execute(sa.text("LOCK TABLE memories, outbox_events IN SHARE MODE"))
    if db.scalar(sa.text("""
        SELECT EXISTS (SELECT 1 FROM memory_gist_batches WHERE cardinality(import_ids) > 0)
        OR EXISTS (SELECT 1 FROM memory_gist_sweeps WHERE state IN ('running', 'paused')
                   AND selection->>'scope' IN ('all', 'imports'))
        OR EXISTS (SELECT 1 FROM outbox_events WHERE topic = 'memory.gist.refresh'
                   AND state IN ('pending', 'in_flight')
                   AND (payload->'imports' IS NOT NULL OR payload->'archive_review' IS NOT NULL))
        OR EXISTS (SELECT 1 FROM memories WHERE archive_reason = 'source_restricted')
    """)):
        raise RuntimeError("旧版本不能核验导入经历的来源、限制或整理范围，请保留当前结构或恢复升级前备份。")
    op.drop_index("ix_gist_cues", "memory_gists")
    op.drop_column("memory_gists", "cues")
    op.drop_column("memory_gist_sweeps", "selection")
    op.drop_index("ix_gist_imports", "memory_gist_batches")
    op.drop_column("memory_gist_batches", "import_ids")
