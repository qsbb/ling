"""Author-offered agenda state and versioned observation checkpoints."""

import sqlalchemy as sa
from alembic import op

revision = "0160_agenda_observation"
down_revision = "0159_media_download_retry"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("schedule_intentions", sa.Column(
        "observation_refs", sa.JSON(), nullable=False, server_default=sa.text("'[]'::json"),
    ))
    op.create_table(
        "agenda_observation_items",
        sa.Column("actor_id", sa.String(64), primary_key=True),
        sa.Column("key", sa.String(128), primary_key=True),
        sa.Column("content", sa.JSON(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("valid_from", sa.DateTime(timezone=True)),
        sa.Column("valid_until", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "valid_until IS NULL OR valid_from IS NULL OR valid_until > valid_from",
            name="ck_agenda_observation_item_interval",
        ),
        sa.CheckConstraint("revision > 0", name="ck_agenda_observation_item_revision"),
    )
    op.create_index(
        "ix_agenda_observation_item_visible",
        "agenda_observation_items", ["actor_id", "enabled", "updated_at"],
    )
    op.create_table(
        "agenda_observation_controls",
        sa.Column("actor_id", sa.String(64), primary_key=True),
        sa.Column("contact_paused", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="0"),
    )
    op.create_table(
        "agenda_observation_checkpoints",
        sa.Column("actor_id", sa.String(64), primary_key=True),
        sa.Column("plan_day", sa.Date(), primary_key=True),
        sa.Column("stamp", sa.String(64)),
        sa.Column("generation", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("pending_stamp", sa.String(64)),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
    )


def downgrade() -> None:
    op.drop_column("schedule_intentions", "observation_refs")
    op.drop_table("agenda_observation_checkpoints")
    op.drop_table("agenda_observation_controls")
    op.drop_table("agenda_observation_items")
