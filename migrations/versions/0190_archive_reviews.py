"""Record the proof at import and exact, independently revocable archive approvals."""

import sqlalchemy as sa
from alembic import op

revision = "0190_archive_reviews"
down_revision = "0189_private_continuity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("memories", sa.Column("import_proof", sa.String(96)))
    op.execute("""
        WITH proofs AS (
            SELECT a.id || '@' || (extract(epoch from a.updated_at)*1000000)::bigint AS tag,
                a.connector_instance || ':' || a.external_account_id AS source_account,
                a.external_account_id AS owner, coalesce(s.merged_into, s.id) AS person
            FROM actor_accounts a JOIN subjects s ON s.id = a.subject_id
            WHERE a.proof IN ('proven', 'admin') AND a.revoked_at IS NULL
              AND (s.merged_into IS NULL OR NOT EXISTS (SELECT FROM users u WHERE u.subject_id = s.id))
        )
        UPDATE memories r SET import_proof = coalesce(p.tag, 'unverified')
        FROM memories m LEFT JOIN proofs p ON p.source_account = m.source_account
            AND p.owner = m.import_source ->> 'owner_qq' AND p.person = m.subject_id
        WHERE r.id = m.id AND m.import_key IS NOT NULL AND m.visibility = 'subject_private'
    """)
    op.create_table(
        "archive_reviews",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("subject_id", sa.String(64), nullable=False),
        sa.Column("user_id", sa.String(64), nullable=False),
        sa.Column("actor_id", sa.String(64), nullable=False),
        sa.Column("persona_id", sa.String(64), nullable=False),
        sa.Column("batch", sa.String(64), nullable=False),
        sa.Column("owner", sa.String(32), nullable=False),
        sa.Column("source_account", sa.String(160), nullable=False),
        sa.Column("source_id", sa.String(64), nullable=False),
        sa.Column("source_holder", sa.String(64), nullable=False),
        sa.Column("claim_id", sa.String(64), nullable=False),
        sa.Column("proof_id", sa.String(64), nullable=False),
        sa.Column("proof_version", sa.DateTime(timezone=True), nullable=False),
        sa.Column("target_window", sa.String(64)),
        sa.Column("target_stamp", sa.String(64)),
        sa.Column("request", sa.String(64), nullable=False),
        sa.Column("result", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True)),
    )
    op.create_index("uq_subject_archive_review", "archive_reviews", ["subject_id", "batch"],
                    unique=True, postgresql_where=sa.text("ended_at IS NULL"))
    op.create_table(
        "archive_review_items",
        sa.Column("review_id", sa.String(64), sa.ForeignKey("archive_reviews.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("memory_id", sa.String(64), sa.ForeignKey("memories.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("fingerprint", sa.String(64), nullable=False),
    )
    op.create_index("ix_review_memory", "archive_review_items", ["memory_id"])


def downgrade() -> None:
    db = op.get_bind()
    db.execute(sa.text("LOCK TABLE archive_reviews, memories IN ACCESS EXCLUSIVE MODE"))
    if db.scalar(sa.text("""
        SELECT EXISTS(SELECT FROM archive_reviews) OR EXISTS(SELECT FROM memories WHERE import_proof IS NOT NULL)
    """)):
        raise RuntimeError("已有按证明版本核准的档案，旧版不能保留撤回记录。请恢复升级前备份。")
    op.drop_table("archive_review_items")
    op.drop_table("archive_reviews")
    op.drop_column("memories", "import_proof")
