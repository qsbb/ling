"""Keep one revocable, short-lived intention per group window."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "0142_group_intentions"
down_revision = "0141_solitude"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "group_intentions",
        sa.Column("window_id", sa.String(64), sa.ForeignKey("windows.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("version", sa.BigInteger(), nullable=False),
        sa.Column("binding", sa.String(64)),
        sa.Column("persona_id", sa.String(64)),
        sa.Column("note", sa.String(160)),
        sa.Column("scope", sa.String(16)),
        sa.Column("source_ids", ARRAY(sa.String(64))),
        sa.Column("source_proof", sa.String(64)),
        sa.Column("decision_id", sa.String(64)),
        sa.Column("created_at", sa.DateTime(timezone=True)),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_group_intentions_expiry", "group_intentions", ["expires_at"])
    # Withdrawal and forgetting run in several processes, sometimes as bulk SQL.
    # Remove derivatives in the same transaction, even when the group is never opened again.
    op.execute("""
        CREATE FUNCTION ling_clear_group_intention() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            target varchar;
            source varchar;
        BEGIN
            IF TG_TABLE_NAME = 'messages' THEN
                target := OLD.window_id;
                source := OLD.id;
            ELSIF TG_TABLE_NAME = 'memory_source_forget_markers' THEN
                target := NEW.window_id;
                source := NEW.message_id;
            ELSE
                target := OLD.id;
            END IF;
            UPDATE group_intentions SET version = version + 1, binding = NULL, persona_id = NULL,
                note = NULL, scope = NULL, source_ids = NULL, source_proof = NULL,
                decision_id = NULL, created_at = NULL, expires_at = NULL
            WHERE window_id = target AND note IS NOT NULL
                AND (source IS NULL OR source = ANY(source_ids));
            RETURN NULL;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER clear_intention_at_source AFTER DELETE OR UPDATE OF
            retracted_at, recalled_at, memory_hidden_at, recovery_record_only, sender_subject_id, window_id
            ON messages FOR EACH ROW EXECUTE FUNCTION ling_clear_group_intention()
    """)
    op.execute("""
        CREATE TRIGGER clear_intention_at_forget AFTER INSERT
            ON memory_source_forget_markers FOR EACH ROW EXECUTE FUNCTION ling_clear_group_intention()
    """)
    op.execute("""
        CREATE TRIGGER clear_intention_at_window AFTER UPDATE OF
            actor_id, persona_id, subject_id, archived, visibility, contact_unavailable_reason,
            platform_account_ref, platform_identity, connector_window_ref, origin_scope,
            origin_instance_id, origin_status ON windows
            FOR EACH ROW
            EXECUTE FUNCTION ling_clear_group_intention()
    """)

    # Compare effective persona at publication. A later switch back must not
    # resurrect an old note. A window override, including explicit null, wins.
    op.execute("""
        CREATE FUNCTION ling_expire_group_persona() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            target varchar;
            instance varchar;
            channel_scope varchar;
            active_persona text;
        BEGIN
            IF TG_TABLE_NAME = 'window_dialogue_overrides' THEN
                target := COALESCE(NEW.window_id, OLD.window_id);
            ELSIF TG_TABLE_NAME = 'instance_dialogue_overrides' THEN
                instance := COALESCE(NEW.instance_id, OLD.instance_id);
                channel_scope := COALESCE(NEW.scope, OLD.scope);
            END IF;
            SELECT payload->>'persona_id' INTO active_persona FROM config_revisions
                WHERE state = 'published' ORDER BY revision DESC LIMIT 1;
            UPDATE group_intentions g SET version = g.version + 1, binding = NULL, persona_id = NULL,
                note = NULL, scope = NULL, source_ids = NULL, source_proof = NULL,
                decision_id = NULL, created_at = NULL, expires_at = NULL
            FROM windows w
            LEFT JOIN window_dialogue_overrides s ON s.window_id = w.id
            LEFT JOIN instance_dialogue_overrides i
                ON i.scope = w.origin_scope AND i.instance_id = w.origin_instance_id
            WHERE g.window_id = w.id AND g.note IS NOT NULL
                AND (target IS NULL OR target = w.id)
                AND (instance IS NULL OR (instance = w.origin_instance_id AND channel_scope = w.origin_scope))
                AND g.persona_id IS DISTINCT FROM COALESCE(CASE
                    WHEN s.overrides ? 'persona_id' THEN s.overrides->>'persona_id'
                    WHEN i.overrides ? 'persona_id' THEN i.overrides->>'persona_id'
                    ELSE COALESCE(active_persona, w.persona_id) END, '');
            RETURN NULL;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER expire_group_global_persona AFTER INSERT OR UPDATE OF state, payload
            ON config_revisions FOR EACH ROW WHEN (NEW.state = 'published')
            EXECUTE FUNCTION ling_expire_group_persona()
    """)
    for table in ("window_dialogue_overrides", "instance_dialogue_overrides"):
        op.execute(f"""
            CREATE TRIGGER expire_group_persona AFTER INSERT OR DELETE OR UPDATE OF overrides
                ON {table} FOR EACH ROW EXECUTE FUNCTION ling_expire_group_persona()
        """)


def downgrade() -> None:
    # No old worker can use these temporary plans. Do not replay them after an upgrade.
    for table in ("window_dialogue_overrides", "instance_dialogue_overrides"):
        op.execute(f"DROP TRIGGER expire_group_persona ON {table}")
    op.execute("DROP TRIGGER expire_group_global_persona ON config_revisions")
    op.execute("DROP FUNCTION ling_expire_group_persona()")
    op.execute("DROP TRIGGER clear_intention_at_window ON windows")
    op.execute("DROP TRIGGER clear_intention_at_forget ON memory_source_forget_markers")
    op.execute("DROP TRIGGER clear_intention_at_source ON messages")
    op.execute("DROP FUNCTION ling_clear_group_intention()")
    op.drop_table("group_intentions")
