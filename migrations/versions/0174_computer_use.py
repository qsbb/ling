"""Bind computer tasks to the original pairing, grant and operation."""

import sqlalchemy as sa
from alembic import op

revision = "0174_computer_use"
down_revision = "0173_intention_window"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""ALTER TABLE desktop_devices
        ADD COLUMN pairing_rev INTEGER NOT NULL DEFAULT 0,
        ADD COLUMN computer_epoch INTEGER NOT NULL DEFAULT 0,
        ADD COLUMN computer_link JSON,
        ADD COLUMN computer_input JSON""")
    op.execute("""CREATE TABLE computer_grants (
        id VARCHAR(64) PRIMARY KEY, actor_id VARCHAR(64) NOT NULL REFERENCES desktop_devices(actor_id),
        owner VARCHAR(64) NOT NULL, pairing_rev INTEGER NOT NULL, revision INTEGER NOT NULL,
        scope_ref VARCHAR(64) NOT NULL, policy JSON NOT NULL,
        expires_at TIMESTAMPTZ, revoked_at TIMESTAMPTZ)""")
    op.create_index("ix_computer_grants_actor_id", "computer_grants", ["actor_id"])
    op.execute("""CREATE TABLE computer_runs (
        id VARCHAR(64) PRIMARY KEY, actor_id VARCHAR(64) NOT NULL REFERENCES desktop_devices(actor_id),
        grant_id VARCHAR(64) NOT NULL REFERENCES computer_grants(id), grant_revision INTEGER NOT NULL,
        request_key VARCHAR(64) NOT NULL, request_digest VARCHAR(64) NOT NULL, source VARCHAR(12) NOT NULL,
        binding JSON NOT NULL, gate TEXT NOT NULL, sealed TEXT NOT NULL, "check" VARCHAR(16) NOT NULL,
        state VARCHAR(16) NOT NULL, revision INTEGER NOT NULL, epoch INTEGER NOT NULL, seq INTEGER NOT NULL,
        reason VARCHAR(48) NOT NULL, outcome VARCHAR(24) NOT NULL, evidence JSON NOT NULL, decision JSON,
        expires_at TIMESTAMPTZ, created_at TIMESTAMPTZ NOT NULL, updated_at TIMESTAMPTZ NOT NULL,
        CONSTRAINT uq_computer_request UNIQUE(actor_id, request_key))""")
    op.create_index("ix_computer_queue", "computer_runs", ["actor_id", "state", "created_at"])
    op.execute("""CREATE TABLE computer_steps (
        id VARCHAR(64) PRIMARY KEY, run_id VARCHAR(64) NOT NULL REFERENCES computer_runs(id),
        seq INTEGER NOT NULL, epoch INTEGER NOT NULL, revision INTEGER NOT NULL, obs_id VARCHAR(64) NOT NULL,
        action VARCHAR(24) NOT NULL, target_key VARCHAR(64) NOT NULL, phase VARCHAR(16) NOT NULL,
        dispatch VARCHAR(16) NOT NULL, effect VARCHAR(16) NOT NULL,
        created_at TIMESTAMPTZ NOT NULL, updated_at TIMESTAMPTZ NOT NULL,
        CONSTRAINT uq_computer_step UNIQUE(run_id, seq))""")
    op.create_index("ix_computer_pending", "computer_steps", ["run_id", "phase"])


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM computer_grants)")):
        raise RuntimeError("仍有电脑授权或操作记录。请保留新增表回退应用，避免丢失在途操作和去重依据。")
    for table in ("computer_steps", "computer_runs", "computer_grants"):
        op.drop_table(table)
    for column in ("computer_input", "computer_link", "computer_epoch", "pairing_rev"):
        op.drop_column("desktop_devices", column)
