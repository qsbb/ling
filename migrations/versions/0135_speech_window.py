"""Keep source identities for new speech connectors and release deleted names."""

import sqlalchemy as sa
from alembic import op

revision = "0135_speech_window"
down_revision = "0134_speech_scopes"
branch_labels = None
depends_on = None

NAMES = "uq_connector_instance_display_name"


def _origins(*, legacy: bool) -> None:
    for table, prefix, check in (
        ("windows", "origin", "ck_window_origin_identity"),
        ("conversation_attempt_snapshots", "instance", "ck_conversation_attempt_instance_identity"),
    ):
        scope = f"{prefix}_scope"
        ident = "origin_instance_id" if prefix == "origin" else "instance_id"
        allowed = f"{scope} IN ('onebot', 'qqbot')"
        if not legacy:
            allowed = f"{scope} NOT IN ('access', 'web')"
            if prefix == "origin":
                allowed += " AND origin_scope = channel"
        op.drop_constraint(check, table, type_="check")
        op.create_check_constraint(
            check, table,
            f"(origin_status = 'known' AND {scope} IS NOT NULL AND {allowed} AND {ident} IS NOT NULL) OR "
            f"(origin_status IN ('unknown', 'not_applicable') AND {scope} IS NULL AND {ident} IS NULL)",
        )


def upgrade() -> None:
    _origins(legacy=False)
    op.drop_constraint(NAMES, "connector_instances", type_="unique")
    op.create_index(NAMES, "connector_instances", ["scope", "display_name"],
                    unique=True, postgresql_where=sa.text("deleted_at IS NULL"))


def downgrade() -> None:
    if op.get_bind().scalar(sa.text(
        "SELECT 1 FROM connector_instances GROUP BY scope, display_name HAVING count(*) > 1 LIMIT 1"
    )):
        raise RuntimeError("已有同名历史实例，需区分显示名后再降级。")
    _origins(legacy=True)
    op.drop_index(NAMES, table_name="connector_instances")
    op.create_unique_constraint(NAMES, "connector_instances", ["scope", "display_name"])
