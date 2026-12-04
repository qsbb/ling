"""Detach receive-only windows from every authentication principal."""

import sqlalchemy as sa
from alembic import op

revision = "0115_recovery_archive_acl"
down_revision = "0114_onebot_inbound_recovery"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("windows", sa.Column("recovery_owner_subject_id", sa.String(64), nullable=True))
    # The old reader joins only by windows.subject_id. Reserve a namespace that
    # neither a login account nor a natural person can ever be allocated.
    op.create_check_constraint("ck_users_no_archive_subject", "users", "left(subject_id, 8) <> 'qrecwin:'")
    op.create_check_constraint("ck_subjects_no_archive_subject", "subjects", "left(id, 8) <> 'qrecwin:'")
    db = op.get_bind()
    # The first input stays in each archive ref even after recall. The route's
    # pointer keeps only its newest window; preserve its archived predecessors.
    db.execute(sa.text("""
        UPDATE windows AS w
        SET recovery_owner_subject_id = b.owner_subject_id, subject_id = 'qrecwin:' || w.id
        FROM onebot_recovery_routes AS r
        JOIN onebot_recovery_receivers AS b
          ON b.actor_id = r.actor_id AND b.instance_id = r.instance_id
        JOIN onebot_recovery_inputs AS i ON i.route_id = r.id
        JOIN messages AS original ON original.id = i.message_id
        WHERE w.channel = 'onebot' AND w.visibility = 'admin_only'
          AND w.connector_window_ref = 'recovery/' || r.id || '/' || i.id
          AND w.actor_id = r.actor_id AND w.subject_id = b.owner_subject_id
          AND original.window_id = w.id AND original.recovery_record_only
    """))
    inconsistent = db.scalar(sa.text("""
        SELECT EXISTS (
            SELECT 1 FROM windows w
            WHERE w.channel = 'onebot' AND w.visibility = 'admin_only'
              AND w.connector_window_ref LIKE 'recovery/%' AND w.recovery_owner_subject_id IS NULL
        ) OR EXISTS (
            SELECT 1 FROM onebot_recovery_routes r JOIN windows w ON w.id = r.window_id
            WHERE w.recovery_owner_subject_id IS NULL OR w.actor_id <> r.actor_id
               OR split_part(w.connector_window_ref, '/', 2) <> r.id
        ) OR EXISTS (
            SELECT 1 FROM messages m JOIN windows w ON w.id = m.window_id
            WHERE m.recovery_record_only AND w.recovery_owner_subject_id IS NULL
        )
    """))
    if inconsistent:
        raise RuntimeError("cannot verify retained OneBot recovery archive ownership; schema upgrade aborted")
    op.create_check_constraint(
        "ck_windows_recovery_acl", "windows",
        "(recovery_owner_subject_id IS NULL AND left(subject_id, 8) <> 'qrecwin:' "
        "AND NOT (channel = 'onebot' AND visibility = 'admin_only' "
        "AND coalesce(connector_window_ref LIKE 'recovery/%', false))) OR "
        "(recovery_owner_subject_id IS NOT NULL AND subject_id = 'qrecwin:' || id "
        "AND channel = 'onebot' AND visibility = 'admin_only' "
        "AND connector_window_ref IS NOT NULL AND connector_window_ref LIKE 'recovery/%' "
        "AND left(recovery_owner_subject_id, 8) <> 'qrecwin:')",
    )
    op.create_index("ix_windows_recovery_owner", "windows",
                    ["actor_id", "recovery_owner_subject_id"],
                    postgresql_where=sa.text("recovery_owner_subject_id IS NOT NULL"))


def downgrade() -> None:
    if op.get_bind().scalar(sa.text(
        "SELECT EXISTS (SELECT 1 FROM onebot_recovery_inputs) OR "
        "EXISTS (SELECT 1 FROM windows WHERE recovery_owner_subject_id IS NOT NULL)"
    )):
        raise RuntimeError("retained OneBot recovery data requires the archive ACL schema")
    op.drop_index("ix_windows_recovery_owner", table_name="windows")
    op.drop_constraint("ck_windows_recovery_acl", "windows", type_="check")
    op.drop_constraint("ck_subjects_no_archive_subject", "subjects", type_="check")
    op.drop_constraint("ck_users_no_archive_subject", "users", type_="check")
    op.drop_column("windows", "recovery_owner_subject_id")
