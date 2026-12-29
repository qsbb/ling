"""Keep OneBot private verification tied to the selected login and receiver."""

import sqlalchemy as sa
from alembic import op

revision = "0188_qq_claims"
down_revision = "0187_topic_scope"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("actor_accounts", sa.Column("private_route", sa.JSON(none_as_null=True)))
    # Keep old proof timestamps intact. A title or an import alone never proves
    # which receiver actually handled a private chat.
    op.execute("""
        WITH paths AS (
          SELECT a.id, coalesce(s.merged_into, s.id) AS owner,
                 min(w.origin_instance_id) AS instance, min(w.platform_account_ref) AS receiver
          FROM actor_accounts a JOIN subjects s ON s.id = a.subject_id
          JOIN windows w ON w.connector_window_ref =
            a.connector_instance || ':private:' || a.external_account_id
          WHERE w.channel = 'onebot' AND w.visibility = 'subject_private'
            AND w.origin_status = 'known' AND NOT w.origin_manually_bound
            AND w.platform_account_ref ~ '^[1-9][0-9]{0,31}$'
            AND w.subject_id = coalesce(s.merged_into, s.id)
            AND (s.merged_into IS NULL OR NOT EXISTS (SELECT FROM users u WHERE u.subject_id = s.id))
            AND a.proof IN ('admin', 'proven') AND a.revoked_at IS NULL
          GROUP BY a.id, coalesce(s.merged_into, s.id)
          HAVING count(DISTINCT (w.origin_instance_id, w.platform_account_ref)) = 1
        )
        UPDATE actor_accounts a SET private_route =
          json_build_object('instance', p.instance, 'receiver', p.receiver, 'subject', p.owner)
        FROM paths p WHERE p.id = a.id
    """)
    op.execute("""
        UPDATE actor_accounts SET private_route = '{"unverified": true}'::json
        WHERE private_route IS NULL AND proof IN ('admin', 'proven')
          AND external_account_id ~ '^[1-9][0-9]{0,31}$'
    """)
    op.create_table(
        "qq_account_claims",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("actor_id", sa.String(64), nullable=False),
        sa.Column("user_id", sa.String(64), nullable=False),
        sa.Column("subject_id", sa.String(64), nullable=False),
        sa.Column("instance_id", sa.String(16), nullable=False),
        sa.Column("namespace", sa.String(64), nullable=False),
        sa.Column("receiver", sa.String(32), nullable=False),
        sa.Column("account", sa.String(32), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("candidate_id", sa.String(64)),
        sa.Column("candidate_version", sa.DateTime(timezone=True)),
        sa.Column("digest", sa.String(64)),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("platform_message_id", sa.String(64)),
        sa.Column("account_id", sa.String(64)),
        sa.Column("confirmed_at", sa.DateTime(timezone=True)),
        sa.Column("ended_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_qq_claim_login", "qq_account_claims", ["user_id", "instance_id", "status"])
    op.create_index("uq_qq_claim_digest", "qq_account_claims", ["digest"], unique=True)


def downgrade() -> None:
    db = op.get_bind()
    db.execute(sa.text("LOCK TABLE actor_accounts, qq_account_claims IN ACCESS EXCLUSIVE MODE"))
    if db.scalar(sa.text("""
        SELECT EXISTS (SELECT FROM actor_accounts WHERE private_route IS NOT NULL)
            OR EXISTS (SELECT FROM qq_account_claims WHERE status IN ('received', 'confirmed'))
    """)):
        raise RuntimeError("已有按接收账号核实的私聊身份，旧版无法保留其边界，请恢复升级前备份。")
    op.drop_table("qq_account_claims")
    op.drop_column("actor_accounts", "private_route")
