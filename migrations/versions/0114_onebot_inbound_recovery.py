"""Add isolated, receive-only OneBot recovery; do not infer historical ownership."""

import sqlalchemy as sa
from alembic import op

revision = "0114_onebot_inbound_recovery"
down_revision = "0113_inbound_diagnostics"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("messages", sa.Column(
        "recovery_record_only", sa.Boolean(), nullable=False, server_default=sa.false()
    ))
    op.create_table(
        "onebot_recovery_receivers",
        sa.Column("actor_id", sa.String(64), primary_key=True),
        sa.Column("instance_id", sa.String(16), primary_key=True),
        sa.Column("owner_subject_id", sa.String(64),
                  sa.ForeignKey("subjects.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("account_digest", sa.String(64), nullable=False),
        sa.Column("epoch", sa.BigInteger(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "onebot_recovery_routes",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("actor_id", sa.String(64), nullable=False),
        sa.Column("instance_id", sa.String(16), nullable=False),
        sa.Column("epoch", sa.BigInteger(), nullable=False),
        sa.Column("group_id", sa.String(32), nullable=False),
        sa.Column("window_id", sa.String(64), sa.ForeignKey("windows.id", ondelete="SET NULL"), unique=True),
        sa.ForeignKeyConstraint(
            ["actor_id", "instance_id"],
            ["onebot_recovery_receivers.actor_id", "onebot_recovery_receivers.instance_id"],
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("actor_id", "instance_id", "epoch", "group_id", name="uq_onebot_recovery_route"),
    )
    op.create_table(
        "onebot_recovery_inputs",
        sa.Column("ordinal", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("id", sa.String(64), nullable=False, unique=True),
        sa.Column("route_id", sa.String(64),
                  sa.ForeignKey("onebot_recovery_routes.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("platform_id", sa.String(128)),
        sa.Column("occurred_at", sa.DateTime(timezone=True)),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("ciphertext", sa.Text()),
        sa.Column("message_id", sa.String(64),
                  sa.ForeignKey("messages.id", ondelete="SET NULL"), unique=True),
        sa.Column("mentions_actor", sa.Boolean()),
        sa.Column("reason", sa.String(40)),
        sa.UniqueConstraint("route_id", "platform_id", name="uq_onebot_recovery_platform"),
    )
    op.create_index("ix_onebot_recovery_pending", "onebot_recovery_inputs", ["route_id", "ordinal"],
                    postgresql_where=sa.text("status = 'saved'"))


def downgrade() -> None:
    # An older binary ignores record_only. Keep this additive schema for binary rollback.
    # An explicit schema downgrade must fail rather than expose or discard retained input.
    if op.get_bind().execute(sa.text(
        "SELECT EXISTS (SELECT 1 FROM onebot_recovery_inputs) OR "
        "EXISTS (SELECT 1 FROM messages WHERE recovery_record_only)"
    )).scalar():
        raise RuntimeError("remove or export the receive-only archive before dropping its schema")
    op.drop_table("onebot_recovery_inputs")
    op.drop_table("onebot_recovery_routes")
    op.drop_table("onebot_recovery_receivers")
    op.drop_column("messages", "recovery_record_only")
