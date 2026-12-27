"""Bind one witnessed excerpt to an explicitly selected private turn."""

import sqlalchemy as sa
from alembic import op

revision = "0185_video_review"
down_revision = "0184_video_library"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Prior observations remain visible in history. Never assume who viewed them.
    op.add_column("video_observations", sa.Column("persona_id", sa.String(64), nullable=True))
    op.add_column("video_observations", sa.Column("media_grant", sa.JSON(), nullable=True))
    op.create_table(
        "video_reviews",
        sa.Column("turn_id", sa.String(64), sa.ForeignKey("turns.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("observation_id", sa.String(64), sa.ForeignKey("video_observations.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("subject_id", sa.String(64), nullable=False),
        sa.Column("stamp", sa.String(64), nullable=False),
    )
    op.create_index("ix_video_reviews_observation_id", "video_reviews", ["observation_id"])
    op.create_index("ix_video_reviews_subject_id", "video_reviews", ["subject_id"])


def downgrade() -> None:
    if op.get_bind().scalar(sa.text(
        "SELECT EXISTS (SELECT 1 FROM video_observations WHERE persona_id IS NOT NULL OR media_grant IS NOT NULL)"
        " OR EXISTS (SELECT 1 FROM video_reviews)"
    )):
        raise RuntimeError("仍有带人设或授权来源的视频记录。请保留当前版本，或恢复升级前的备份。")
    op.drop_table("video_reviews")
    op.drop_column("video_observations", "media_grant")
    op.drop_column("video_observations", "persona_id")
