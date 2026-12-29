"""Keep the participant's chosen scope on the topic itself."""

import re
from unicodedata import normalize

import sqlalchemy as sa
from alembic import op

revision = "0187_topic_scope"
down_revision = "0186_merge_voice_video"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # NULL keeps older rows distinguishable. Their source may no longer be visible.
    op.add_column("relationship_preferences", sa.Column("proactive_only", sa.Boolean(), nullable=True))

    # Older edits could rename the visible topic without updating its lookup key.
    # Restore unambiguous keys, without deleting or merging conflicting settings.
    db = op.get_bind()
    rows = db.execute(sa.text("""
        SELECT id, key, text FROM relationship_preferences
        WHERE kind = 'boundary' AND key <> text ORDER BY updated_at DESC, id
    """))
    for entry_id, old, topic in rows:
        key = re.sub(r"[\W_]+", "", normalize("NFKC", topic).casefold())
        if key == old or not 2 <= len(key) <= 160:
            continue
        db.execute(sa.text("""
            UPDATE relationship_preferences p SET key = :key
            WHERE p.id = :id AND NOT EXISTS (
                SELECT 1 FROM relationship_preferences other
                WHERE (other.actor_id, other.subject_id, other.scope, other.kind) =
                      (p.actor_id, p.subject_id, p.scope, p.kind) AND other.key = :key
            )
        """), {"id": entry_id, "key": key})


def downgrade() -> None:
    db = op.get_bind()
    db.execute(sa.text("LOCK TABLE relationship_preferences IN ACCESS EXCLUSIVE MODE"))
    if db.scalar(sa.text(
        "SELECT EXISTS (SELECT 1 FROM relationship_preferences WHERE proactive_only IS TRUE)"
    )):
        raise RuntimeError("仍有仅限主动提起的话题设置。旧版无法保留该范围，请保留当前版本或恢复升级前的备份。")
    op.drop_column("relationship_preferences", "proactive_only")
