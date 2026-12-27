"""Owner recommendations and independently verifiable per-part reading history."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "0184_video_library"
down_revision = "0183_import_aliases"
branch_labels = None
depends_on = None


def _item(*, primary=False):
    return sa.Column("item_id", sa.String(64), sa.ForeignKey("video_items.id", ondelete="CASCADE"),
                     nullable=False, primary_key=primary)


def _timestamps():
    return [sa.Column(name, sa.DateTime(timezone=True), nullable=False) for name in ("created_at", "updated_at")]


def upgrade() -> None:
    op.create_table(
        "video_items",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("actor_id", sa.String(64), nullable=False),
        sa.Column("subject_id", sa.String(64), nullable=False),
        sa.Column("platform", sa.String(24), nullable=False),
        sa.Column("source_key", sa.String(160), nullable=False),
        sa.Column("title", sa.String(240), nullable=False),
        sa.Column("author", sa.String(120), nullable=False),
        sa.Column("details", sa.JSON(), nullable=False),
        sa.Column("saved", sa.Boolean(), nullable=False),
        sa.Column("favorite", sa.Boolean(), nullable=False),
        sa.Column("hidden", sa.Boolean(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("progress", sa.JSON(), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True)),
        *_timestamps(),
        sa.UniqueConstraint("actor_id", "subject_id", "platform", "source_key", name="uq_video_source"),
    )
    op.create_index("ix_video_library", "video_items", ["actor_id", "subject_id", "platform", "updated_at"])
    op.create_table(
        "video_suggestions",
        sa.Column("id", sa.String(64), primary_key=True),
        _item(),
        sa.Column("start_sec", sa.Integer(), nullable=False),
        sa.Column("message", sa.String(300), nullable=False),
        sa.Column("state", sa.String(24), nullable=False),
        *_timestamps(),
        sa.UniqueConstraint("item_id", "start_sec", name="uq_video_suggestion"),
    )
    op.create_table(
        "video_observations",
        sa.Column("id", sa.String(64), primary_key=True),
        _item(),
        sa.Column("activity_id", sa.String(64), nullable=False),
        sa.Column("evidence", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_video_history", "video_observations", ["item_id", "created_at"])
    op.create_index("ix_video_observations_activity_id", "video_observations", ["activity_id"])
    op.create_table(
        "video_samples", _item(primary=True),
        sa.Column("positions_ms", ARRAY(sa.Integer()), nullable=False),
        sa.Column("frames", ARRAY(sa.LargeBinary()), nullable=False),
    )


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM video_items)")):
        raise RuntimeError("片库中有视频、建议或进度。请先导出并清空片库，或恢复升级前的备份。")
    for table in ("video_samples", "video_observations", "video_suggestions", "video_items"):
        op.drop_table(table)
