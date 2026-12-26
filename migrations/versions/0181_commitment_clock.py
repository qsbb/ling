"""Give each live agreement its own due event, preserving unknown durations."""

import sqlalchemy as sa
from alembic import op

revision = "0181_commitment_clock"
down_revision = "0180_day_focus"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("commitments", sa.Column("reserved_until", sa.DateTime(timezone=True)))
    op.add_column("commitments", sa.Column("reminder_event_id", sa.String(length=64)))
    op.create_check_constraint(
        "ck_commitments_reservation", "commitments", "reserved_until IS NULL OR reserved_until >= due_at",
    )
    # Never infer an old promise's duration from its wording. Do not copy
    # text into the queue. Past-due events are ready on startup.
    op.execute("""
        WITH scheduled AS (
            UPDATE commitments SET reminder_event_id='due_' || gen_random_uuid()::text
            WHERE state='active'
            RETURNING id, subject_id, due_at, reminder_event_id
        )
        INSERT INTO outbox_events
            (id, topic, payload, subject_id, forget_generation, state, attempts, available_at, created_at)
        SELECT c.reminder_event_id, 'commitment.dispatch',
               json_build_object('commitment_id', c.id, 'event_id', c.reminder_event_id),
               c.subject_id, COALESCE(s.forget_generation, 0), 'pending', 0, c.due_at, now()
        FROM scheduled c LEFT JOIN subjects s ON s.id=c.subject_id
    """)


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM commitments WHERE reserved_until IS NOT NULL)")):
        raise RuntimeError("已有明确时长或时点提醒。旧版无法保留这两类约定的区别，请保留当前结构或还原升级前备份。")
    # Older handlers scan the whole actor. Restore just their periodic trigger.
    op.execute("""
        DELETE FROM outbox_events
        WHERE topic='commitment.dispatch' AND payload->>'event_id'=id
    """)
    op.drop_constraint("ck_commitments_reservation", "commitments", type_="check")
    op.drop_column("commitments", "reminder_event_id")
    op.drop_column("commitments", "reserved_until")
