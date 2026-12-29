"""Preserve evidence dependency when a media row is later deleted (FK SET NULL)."""

from alembic import op

revision = "0194_attachment_retention"
down_revision = "0193_group_evidence"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        UPDATE message_attachments
        SET platform_ref = (platform_ref::jsonb || jsonb_build_object('evidence_bound', true))::json
        WHERE evidence_id IS NOT NULL AND kind IN ('image', 'emoji')
          AND (platform_ref ->> 'evidence_bound') IS DISTINCT FROM 'true'
    """)


def downgrade() -> None:
    # An older reader ignores extra reference metadata. Removing it would sever the
    # dependency forever on a downgrade/upgrade after media deletion.
    bind = op.get_bind()
    from sqlalchemy import text

    if bind.execute(text("""
        SELECT EXISTS (SELECT 1 FROM message_attachments
            WHERE platform_ref ->> 'evidence_bound' = 'true' AND evidence_id IS NULL)
    """)).scalar():
        raise RuntimeError("原图证据已清理，旧版可能重新请求失效资源。请从备份恢复。")
