"""Pin each video read to the result it actually observed."""

import sqlalchemy as sa
from alembic import op

revision = "0150_video_receipts"
down_revision = "0149_gist_decisions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 原描述可能早已更正，不能用当前内容给过去的回执补签。
    op.add_column("media_read_jobs", sa.Column("result_digest", sa.String(64), nullable=True))


def downgrade() -> None:
    db = op.get_bind()
    db.execute(sa.text("LOCK TABLE media_read_jobs IN ACCESS EXCLUSIVE MODE"))
    if db.scalar(
        sa.text(
            """SELECT EXISTS (
                SELECT 1 FROM media_read_jobs
                WHERE result_digest IS NOT NULL
                OR (left(call_id, 7) = 'wvideo_' AND state IN ('pending', 'running'))
            )"""
        )
    ):
        raise RuntimeError("仍有视频核验依据或持续事项在途，请保留当前架构并使用兼容备份回退")
    op.drop_column("media_read_jobs", "result_digest")
