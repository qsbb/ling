"""One audience per verified platform group. Keep physical message and receipt addresses."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0191_group_sources"
down_revision = "0190_archive_reviews"
branch_labels = None
depends_on = None


def _times():
    return [
        sa.Column(key, sa.DateTime(timezone=True), nullable=False)
        for key in ("created_at", "updated_at")
    ]


def upgrade() -> None:
    op.create_table(
        "group_identities",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("actor_id", sa.String(64), nullable=False),
        sa.Column("namespace", sa.String(160), nullable=False),
        sa.Column("external_id", sa.String(128), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("primary_window", sa.String(64)),
        sa.Column("paused", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("settings", JSONB(), nullable=False, server_default="{}"),
        sa.Column("ended_at", sa.DateTime(timezone=True)),
        *_times(),
    )
    op.create_index("uq_group_external", "group_identities", ["actor_id", "namespace", "external_id"],
                    unique=True, postgresql_where=sa.text("ended_at IS NULL"))
    op.create_table(
        "group_sources",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("group_id", sa.String(64), sa.ForeignKey("group_identities.id", ondelete="CASCADE"), nullable=False),
        sa.Column("window_id", sa.String(64), sa.ForeignKey("windows.id", ondelete="CASCADE"), nullable=False),
        sa.Column("receiver", sa.String(128), nullable=False),
        sa.Column("instance", sa.String(16)),
        sa.Column("reference", sa.String(256), nullable=False),
        sa.Column("evidence", sa.String(20), nullable=False),
        sa.Column("generation", sa.Integer()),
        sa.Column("excluded", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("from_sequence", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("through_sequence", sa.BigInteger()),
        sa.Column("valid_from", sa.DateTime(timezone=True), nullable=False),
        sa.Column("valid_to", sa.DateTime(timezone=True)),
        *_times(),
        sa.UniqueConstraint("window_id", "from_sequence", name="uq_group_source_start"),
        sa.CheckConstraint("from_sequence >= 0 AND (through_sequence IS NULL OR through_sequence >= from_sequence)",
                           name="ck_group_source_interval"),
    )
    op.create_index("uq_group_current_source", "group_sources", ["window_id"], unique=True,
                    postgresql_where=sa.text("through_sequence IS NULL"))
    op.create_index("ix_group_sources_group", "group_sources", ["group_id", "window_id"])
    op.add_column("messages", sa.Column("platform_received_at", sa.DateTime(timezone=True)))
    # No title matching or blanket inference from today's logged-in account.
    op.execute("""
        CREATE TEMP TABLE group_candidates ON COMMIT DROP AS
        WITH native AS (
            SELECT w.*, substring(w.connector_window_ref from ':group:([^:]+)$') AS peer
            FROM windows w
            WHERE w.visibility = 'group_scope' AND w.channel IN ('onebot', 'qqbot')
              AND w.recovery_owner_subject_id IS NULL AND NOT w.origin_manually_bound
              AND w.connector_window_ref ~ '^.+:group:[^:]+$' AND w.platform_identity IS NOT NULL
              AND w.platform_account_ref IS NOT NULL AND w.platform_account_ref <> ''
        )
        SELECT n.id, n.actor_id, n.origin_instance_id, n.connector_window_ref,
               n.created_at, n.peer, n.platform_account_ref,
               CASE WHEN n.channel = 'onebot' THEN 'qq' ELSE 'qqbot:' || n.platform_account_ref END AS ns,
               CASE WHEN n.origin_status = 'known' THEN 'native' ELSE 'import' END AS evidence
        FROM native n
        WHERE length(n.peer) <= 128 AND (
            (n.channel = 'qqbot' AND n.origin_status = 'known')
            OR (n.channel = 'onebot' AND n.peer ~ '^[1-9][0-9]{0,31}$'
                AND n.platform_account_ref ~ '^[1-9][0-9]{0,31}$' AND (
                 n.origin_status = 'known' OR EXISTS (
                    SELECT FROM memories m JOIN actor_accounts a
                    ON m.source_account = a.connector_instance || ':' || a.external_account_id
                    JOIN subjects s ON s.id = a.subject_id
                    WHERE m.source_window_id = n.id AND m.subject_id = n.subject_id
                      AND m.visibility = 'group_scope' AND m.source_visibility = 'group_scope'
                      AND m.import_key IS NOT NULL AND m.import_source ->> 'group_id' = n.peer
                      AND m.import_source ->> 'owner_qq' = a.external_account_id
                      AND m.import_source ->> 'bot_qq' = n.platform_account_ref
                      AND a.proof IN ('admin','proven') AND a.revoked_at IS NULL
                      AND (s.id = n.subject_id OR (s.merged_into = n.subject_id
                          AND NOT EXISTS (SELECT FROM users u WHERE u.subject_id = s.id)))
                      AND NOT m.retracted AND m.archived_at IS NULL
                      AND m.archive_reason IS DISTINCT FROM 'source_restricted'
                      AND NOT EXISTS (SELECT FROM memory_import_forget_markers f WHERE f.source_key = m.import_key)
                 )
            ))
        )
    """)
    op.execute("""
        INSERT INTO group_identities(id, actor_id, namespace, external_id, created_at, updated_at)
        SELECT 'grp_' || replace(gen_random_uuid()::text, '-', ''), actor_id, ns, peer, min(created_at), now()
        FROM group_candidates GROUP BY actor_id, ns, peer
    """)
    op.execute("""
        INSERT INTO group_sources(id, group_id, window_id, receiver, instance, reference, evidence,
                                  valid_from, created_at, updated_at)
        SELECT 'gsrc_' || replace(gen_random_uuid()::text, '-', ''), g.id, c.id, c.platform_account_ref,
               c.origin_instance_id, c.connector_window_ref, c.evidence, c.created_at, now(), now()
        FROM group_candidates c JOIN group_identities g
        ON g.actor_id = c.actor_id AND g.namespace = c.ns AND g.external_id = c.peer
    """)


def downgrade() -> None:
    db = op.get_bind()
    db.execute(sa.text("LOCK TABLE group_identities, group_sources IN ACCESS EXCLUSIVE MODE"))
    if db.scalar(sa.text("SELECT EXISTS(SELECT FROM group_identities)")):
        raise RuntimeError("已有跨接收号的群来源，旧版不能保留群级隔离与参与范围。请恢复升级前备份。")
    op.drop_column("messages", "platform_received_at")
    op.drop_table("group_sources")
    op.drop_table("group_identities")
