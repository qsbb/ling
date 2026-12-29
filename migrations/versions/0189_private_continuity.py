"""Freeze old private scopes, distinguish the imported archive from its projected experiences."""

import sqlalchemy as sa
from alembic import op

revision = "0189_private_continuity"
down_revision = "0188_qq_claims"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "private_continuity",
        sa.Column("subject_id", sa.String(64), primary_key=True),
        sa.Column("original", sa.JSON(), nullable=False),
        sa.Column("choices", sa.JSON(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.add_column("memories", sa.Column("import_batch", sa.String(64)))
    op.create_index("ix_private_import_batch", "memories", ["subject_id", "import_batch"],
                    postgresql_where=sa.text("import_batch IS NOT NULL"))
    # Historical files have no persisted upload id. Describe only the
    # verifiable source cohort, never infer this from title or topic.
    op.execute("""
        UPDATE memories SET import_batch = encode(sha256(convert_to(
            json_build_array('legacy', subject_id, source_account, import_source ->> 'owner_qq',
                coalesce(import_source ->> 'bot_qq', import_source ->> 'selected_bot_qq'),
                import_source ->> 'library', import_source ->> 'persona_id',
                import_source ->> 'target_actor', import_source ->> 'target_persona')::text, 'UTF8')), 'hex')
        WHERE visibility = 'subject_private' AND source_visibility = 'subject_private'
          AND import_key IS NOT NULL AND source_account IS NOT NULL
          AND import_source ->> 'owner_qq' IS NOT NULL
          AND import_source ->> 'target_actor' IS NOT NULL
          AND import_source ->> 'target_persona' IS NOT NULL
    """)
    # O(number of endpoints) even for a login with thousands of windows.
    # Absence of an old permission is significant and also gets a ledger.
    op.execute("""
        WITH affected AS (
            SELECT DISTINCT subject_id FROM windows
            WHERE channel = 'onebot' AND visibility = 'subject_private'
            UNION
            SELECT DISTINCT private_route ->> 'subject' FROM actor_accounts
            WHERE private_route ->> 'subject' IS NOT NULL
        ), origins AS (
            SELECT w.subject_id, w.id, json_build_object(
                'actor', w.actor_id, 'persona', w.persona_id, 'channel', w.channel,
                'identity', w.platform_identity, 'instance', w.origin_instance_id,
                'receiver', w.platform_account_ref, 'reference', w.connector_window_ref,
                'binding', a.id, 'holder', a.subject_id,
                'version', (extract(epoch from a.updated_at) * 1000000)::bigint,
                'policy', p.revision, 'consent', c.revision,
                'grant', CASE WHEN w.channel = 'web' OR a.consent_revision < c.revision THEN c.id END
            ) endpoint
            FROM affected f JOIN windows w ON w.subject_id = f.subject_id
            JOIN subjects s ON s.id = f.subject_id AND s.merged_into IS NULL
            LEFT JOIN session_policies p ON p.subject_id = f.subject_id AND p.mode = 'continuous'
            LEFT JOIN consent_rules c ON c.subject_id = f.subject_id AND c.scope = 'memory.cross_device'
                AND c.granted AND (c.valid_until IS NULL OR c.valid_until > now())
            LEFT JOIN actor_accounts a ON w.channel <> 'web' AND
                a.connector_instance || ':private:' || a.external_account_id = w.connector_window_ref
            LEFT JOIN subjects h ON h.id = a.subject_id
            WHERE NOT w.archived AND w.visibility = 'subject_private' AND w.recovery_owner_subject_id IS NULL
              AND (w.channel = 'web' OR (
                w.origin_status = 'known' AND a.revoked_at IS NULL AND a.proof IN ('proven', 'admin')
                AND (h.id = s.id OR (h.merged_into = s.id AND NOT EXISTS (SELECT FROM users u WHERE u.subject_id = h.id)))
                AND (w.channel <> 'onebot' OR (a.private_route ->> 'instance' = w.origin_instance_id
                     AND a.private_route ->> 'receiver' = w.platform_account_ref
                     AND a.private_route ->> 'subject' = s.id))))
        )
        INSERT INTO private_continuity(subject_id, original, choices, revision, updated_at)
        SELECT f.subject_id, coalesce(json_object_agg(o.id, o.endpoint)
            FILTER (WHERE o.id IS NOT NULL), '{}'::json), '{}'::json, 0, now()
        FROM affected f LEFT JOIN origins o ON f.subject_id = o.subject_id
        GROUP BY f.subject_id
    """)


def downgrade() -> None:
    db = op.get_bind()
    db.execute(sa.text("LOCK TABLE private_continuity, memories IN ACCESS EXCLUSIVE MODE"))
    if db.scalar(sa.text("SELECT EXISTS(SELECT FROM private_continuity)")):
        raise RuntimeError("已有按来源限定的接续范围，旧版将扩大授权。请恢复升级前备份。")
    op.drop_table("private_continuity")
    op.drop_column("memories", "import_batch")
