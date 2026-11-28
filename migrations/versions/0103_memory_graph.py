"""Store source-grounded event and period nodes for the memory star map."""

import sqlalchemy as sa
from alembic import op


revision = "0103_memory_graph"
down_revision = "0102_memory_continuity_merge"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "memory_graph_events",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("subject_id", sa.String(64), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("summary_origin", sa.String(32), nullable=False, server_default="source_compilation"),
        sa.Column("visibility", sa.String(32), nullable=False),
        sa.Column("source_visibility", sa.String(32), nullable=False),
        sa.Column("source_window_id", sa.String(64)),
        sa.Column("occurred_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("occurred_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("source_event_ids", sa.JSON(), nullable=False, server_default=sa.text("'[]'::json")),
        sa.Column("confidence", sa.Float()),
        sa.Column("dedupe_key", sa.String(128), nullable=False),
        sa.Column("state", sa.String(16), nullable=False, server_default="active"),
        sa.Column("invalidated_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("subject_id", "dedupe_key", name="uq_memory_graph_events_dedupe"),
        sa.CheckConstraint("state IN ('active', 'invalidated')", name="ck_memory_graph_events_state"),
    )
    op.create_index("ix_memory_graph_events_subject_id", "memory_graph_events", ["subject_id"])
    op.create_index("ix_memory_graph_events_subject_time", "memory_graph_events", ["subject_id", "occurred_start"])
    op.create_index("ix_memory_graph_events_subject_state", "memory_graph_events", ["subject_id", "state"])
    op.create_index("ix_memory_graph_events_source_visibility", "memory_graph_events", ["source_visibility"])
    op.create_index("ix_memory_graph_events_source_window_id", "memory_graph_events", ["source_window_id"])
    op.create_index("ix_memory_graph_events_occurred_start", "memory_graph_events", ["occurred_start"])

    op.create_table(
        "memory_graph_event_sources",
        sa.Column("event_id", sa.String(64), nullable=False),
        sa.Column("source_kind", sa.String(16), nullable=False),
        sa.Column("source_id", sa.String(64), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False, server_default="0"),
        sa.ForeignKeyConstraint(["event_id"], ["memory_graph_events.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("event_id", "source_kind", "source_id"),
    )
    op.create_index("ix_memory_graph_event_sources_source", "memory_graph_event_sources", ["source_kind", "source_id"])

    op.create_table(
        "memory_graph_themes",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("subject_id", sa.String(64), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("summary_origin", sa.String(32), nullable=False, server_default="topic_compilation"),
        sa.Column("visibility", sa.String(32), nullable=False),
        sa.Column("source_visibility", sa.String(32), nullable=False),
        sa.Column("source_window_id", sa.String(64)),
        sa.Column("period_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("period_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("topic_terms", sa.JSON(), nullable=False, server_default=sa.text("'[]'::json")),
        sa.Column("confidence", sa.Float()),
        sa.Column("dedupe_key", sa.String(128), nullable=False),
        sa.Column("state", sa.String(16), nullable=False, server_default="active"),
        sa.Column("invalidated_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("subject_id", "dedupe_key", name="uq_memory_graph_themes_dedupe"),
        sa.CheckConstraint("state IN ('active', 'invalidated')", name="ck_memory_graph_themes_state"),
    )
    op.create_index("ix_memory_graph_themes_subject_id", "memory_graph_themes", ["subject_id"])
    op.create_index("ix_memory_graph_themes_subject_time", "memory_graph_themes", ["subject_id", "period_start"])
    op.create_index("ix_memory_graph_themes_source_visibility", "memory_graph_themes", ["source_visibility"])
    op.create_index("ix_memory_graph_themes_source_window_id", "memory_graph_themes", ["source_window_id"])
    op.create_index("ix_memory_graph_themes_period_start", "memory_graph_themes", ["period_start"])

    op.create_table(
        "memory_graph_theme_members",
        sa.Column("theme_id", sa.String(64), nullable=False),
        sa.Column("event_id", sa.String(64), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False, server_default="0"),
        sa.ForeignKeyConstraint(["theme_id"], ["memory_graph_themes.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["event_id"], ["memory_graph_events.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("theme_id", "event_id"),
    )
    op.create_index("ix_memory_graph_theme_members_event", "memory_graph_theme_members", ["event_id"])


def downgrade() -> None:
    op.drop_index("ix_memory_graph_theme_members_event", table_name="memory_graph_theme_members")
    op.drop_table("memory_graph_theme_members")
    op.drop_index("ix_memory_graph_themes_period_start", table_name="memory_graph_themes")
    op.drop_index("ix_memory_graph_themes_source_window_id", table_name="memory_graph_themes")
    op.drop_index("ix_memory_graph_themes_source_visibility", table_name="memory_graph_themes")
    op.drop_index("ix_memory_graph_themes_subject_time", table_name="memory_graph_themes")
    op.drop_index("ix_memory_graph_themes_subject_id", table_name="memory_graph_themes")
    op.drop_table("memory_graph_themes")
    op.drop_index("ix_memory_graph_event_sources_source", table_name="memory_graph_event_sources")
    op.drop_table("memory_graph_event_sources")
    op.drop_index("ix_memory_graph_events_occurred_start", table_name="memory_graph_events")
    op.drop_index("ix_memory_graph_events_source_window_id", table_name="memory_graph_events")
    op.drop_index("ix_memory_graph_events_source_visibility", table_name="memory_graph_events")
    op.drop_index("ix_memory_graph_events_subject_state", table_name="memory_graph_events")
    op.drop_index("ix_memory_graph_events_subject_time", table_name="memory_graph_events")
    op.drop_index("ix_memory_graph_events_subject_id", table_name="memory_graph_events")
    op.drop_table("memory_graph_events")
