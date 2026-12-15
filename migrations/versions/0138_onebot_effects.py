"""Keep OneBot send evidence across uncommitted worker operations."""

import sqlalchemy as sa
from alembic import op

revision = "0138_onebot_effects"
down_revision = "0137_autonomy_defaults"
branch_labels = None
depends_on = None


def _deferred(*, uncertain: bool) -> None:
    states = "'pending', 'claimed', 'delivered', 'cancelled', 'failed'"
    if uncertain:
        states += ", 'uncertain'"
    op.drop_constraint("ck_deferred_replies_state", "deferred_replies", type_="check")
    op.create_check_constraint("ck_deferred_replies_state", "deferred_replies", f"state IN ({states})")


def upgrade() -> None:
    op.create_table(
        "onebot_effect_attempts",
        sa.Column("effect_key", sa.String(64), primary_key=True),
        sa.Column("binding", sa.String(64), nullable=False),
        sa.Column("operation_id", sa.String(64), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("claim", sa.String(64), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("evidence", sa.Text(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "state IN ('dispatching','confirmed','unknown','refused','not_written')",
            name="ck_onebot_effect_state",
        ),
    )
    op.create_index("ix_onebot_effect_attempts_operation_id", "onebot_effect_attempts", ["operation_id"])
    op.create_index("ix_onebot_effect_state_updated", "onebot_effect_attempts", ["state", "updated_at"])
    _deferred(uncertain=True)


def downgrade() -> None:
    db = op.get_bind()
    if db.scalar(sa.text(
        "SELECT EXISTS(SELECT 1 FROM onebot_effect_attempts WHERE state IN ('unknown','dispatching')) "
        "OR EXISTS(SELECT 1 FROM deferred_replies WHERE state='uncertain')"
    )):
        raise RuntimeError("仍有 OneBot 发送结果未知，不能丢弃防重记录")
    _deferred(uncertain=False)
    op.drop_table("onebot_effect_attempts")
