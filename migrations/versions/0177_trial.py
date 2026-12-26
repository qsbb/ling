"""One revocable trial for a reader of a verified private manuscript."""

import sqlalchemy as sa
from alembic import op

revision = "0177_trial"
down_revision = "0176_study"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "work_trials",
        sa.Column("work_id", sa.String(64), primary_key=True),
        sa.Column("invitation_seq", sa.Integer(), nullable=False),
        sa.Column("id", sa.String(64), nullable=False, unique=True),
        sa.Column("actor_id", sa.String(64), nullable=False),
        sa.Column("owner_id", sa.String(64), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("subject_id", sa.String(64), nullable=False),
        sa.Column("invitation_id", sa.String(64), sa.ForeignKey("messages.id", ondelete="CASCADE"), nullable=False),
        sa.Column("reply_id", sa.String(64), sa.ForeignKey("messages.id", ondelete="CASCADE"), nullable=False),
        sa.Column("source", sa.String(64), nullable=False),
        sa.Column("authorization", sa.String(64), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("claimed_at", sa.DateTime(timezone=True)),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("sealed", sa.Text()),
        sa.ForeignKeyConstraint(
            ["work_id", "invitation_seq"], ["work_events.work_id", "work_events.seq"], ondelete="CASCADE",
        ),
    )
    op.create_index("ix_work_trials_subject_id", "work_trials", ["subject_id"])
    op.create_index("ix_work_trial_waiting", "work_trials", ["actor_id", "state", "created_at"])
    op.create_index("ix_work_trial_expiry", "work_trials", ["actor_id", "expires_at"])


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM work_trials)")):
        raise RuntimeError("仍有试改许可或试稿。请先确认保留方式，撤回后才能移除此表。")
    op.drop_table("work_trials")
