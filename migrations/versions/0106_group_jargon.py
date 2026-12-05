"""Add OneBot group vocabulary and culture settings."""

import sqlalchemy as sa
from alembic import op

revision = "0106_group_jargon"
down_revision = "0105_sticker_candidates"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("turns", sa.Column("group_interest", sa.JSON()), if_not_exists=True)
    op.create_table(
        "group_jargon",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("group_id", sa.String(64), nullable=False),
        sa.Column("term", sa.String(96), nullable=False),
        sa.Column("meaning", sa.Text, nullable=False),
        sa.Column("usage_example", sa.Text, nullable=False, server_default=""),
        sa.Column("tone", sa.String(48), nullable=False, server_default=""),
        sa.Column("weight", sa.Float, nullable=False, server_default="1.0"),
        sa.Column("source", sa.String(16), nullable=False, server_default="manual"),
        sa.Column("visibility", sa.String(16), nullable=False, server_default="group_only"),
        sa.Column("enabled", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("group_id", "term", name="uq_group_jargon_group_term"),
        sa.CheckConstraint("source IN ('auto', 'manual')", name="ck_group_jargon_source"),
        sa.CheckConstraint(
            "visibility IN ('group_only', 'cross_group_ok')", name="ck_group_jargon_visibility"
        ),
        sa.CheckConstraint("weight >= 0", name="ck_group_jargon_weight"),
        if_not_exists=True,
    )
    op.create_index("ix_group_jargon_group_id", "group_jargon", ["group_id"], if_not_exists=True)
    op.create_table(
        "group_culture_settings",
        sa.Column("group_id", sa.String(64), primary_key=True),
        sa.Column("jargon_learning_enabled", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("allow_cross_group_export", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("activity_level", sa.Float, nullable=False, server_default="0.5"),
        sa.Column("repeat_willingness", sa.Float, nullable=False, server_default="0.2"),
        sa.Column("poke_preference", sa.String(16), nullable=False, server_default="auto"),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("activity_level BETWEEN 0 AND 1", name="ck_group_culture_activity"),
        sa.CheckConstraint("repeat_willingness BETWEEN 0 AND 1", name="ck_group_culture_repeat"),
        sa.CheckConstraint(
            "poke_preference IN ('auto', 'poke_back', 'banter', 'ignore')",
            name="ck_group_culture_poke",
        ),
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_column("turns", "group_interest", if_exists=True)
    op.drop_table("group_culture_settings", if_exists=True)
    op.drop_index("ix_group_jargon_group_id", table_name="group_jargon", if_exists=True)
    op.drop_table("group_jargon", if_exists=True)
