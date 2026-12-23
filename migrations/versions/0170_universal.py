"""Separate device registration, per-window grants and durable dispatch from presets."""

from alembic import op

revision = "0170_universal"
down_revision = "0169_group_limit_legacy"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""CREATE TABLE universal_endpoints (
        id VARCHAR(64) PRIMARY KEY, actor_id VARCHAR(64) NOT NULL, name VARCHAR(80) NOT NULL,
        transport VARCHAR(24) NOT NULL, url VARCHAR(1024) NOT NULL, device VARCHAR(96) NOT NULL,
        token TEXT NOT NULL, ips TEXT NOT NULL, enabled BOOLEAN NOT NULL, deleted BOOLEAN NOT NULL,
        version INTEGER NOT NULL, generation INTEGER NOT NULL, lease VARCHAR(64) NOT NULL,
        until TIMESTAMPTZ, ready BOOLEAN NOT NULL, catalog JSON NOT NULL)""")
    op.execute("""CREATE TABLE universal_rules (
        id VARCHAR(64) PRIMARY KEY, endpoint VARCHAR(64) NOT NULL REFERENCES universal_endpoints(id),
        source VARCHAR(96) NOT NULL, capability VARCHAR(96) NOT NULL, binding VARCHAR(64) NOT NULL,
        policy VARCHAR(20) NOT NULL, mode VARCHAR(16) NOT NULL, version INTEGER NOT NULL,
        CONSTRAINT uq_universal_grant UNIQUE(endpoint, source, capability))""")
    op.create_index("ix_universal_rules_source", "universal_rules", ["source"])
    op.execute("""CREATE TABLE universal_calls (
        id VARCHAR(64) PRIMARY KEY, endpoint VARCHAR(64) NOT NULL REFERENCES universal_endpoints(id),
        rule VARCHAR(64) NOT NULL REFERENCES universal_rules(id), source VARCHAR(96) NOT NULL,
        turn_id VARCHAR(96) NOT NULL, state VARCHAR(24) NOT NULL, context JSON NOT NULL,
        sealed TEXT NOT NULL, expires TIMESTAMPTZ NOT NULL, generation INTEGER NOT NULL,
        sequence INTEGER NOT NULL, evidence JSON NOT NULL, created_at TIMESTAMPTZ NOT NULL,
        updated_at TIMESTAMPTZ NOT NULL)""")
    op.create_index("ix_universal_calls_source", "universal_calls", ["source"])
    op.create_index("ix_universal_pending", "universal_calls", ["endpoint", "state", "created_at"])


def downgrade() -> None:
    for table in ("universal_calls", "universal_rules", "universal_endpoints"):
        op.drop_table(table)
