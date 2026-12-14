"""Allow installed connectors to own a stable instance namespace."""

import sqlalchemy as sa
from alembic import op

revision = "0134_speech_scopes"
down_revision = "0133_window_tool_limits"
branch_labels = None
depends_on = None


def _replace(check: str) -> None:
    op.drop_constraint("ck_connector_instance_scope", "connector_instances", type_="check")
    op.create_check_constraint("ck_connector_instance_scope", "connector_instances", check)


def upgrade() -> None:
    _replace("scope ~ '^[a-z][a-z0-9_-]{0,15}$'")


def downgrade() -> None:
    known = "scope IN ('onebot', 'qqbot', 'access', 'custom_http')"
    if op.get_bind().scalar(sa.text(f"SELECT 1 FROM connector_instances WHERE NOT ({known}) LIMIT 1")):
        raise RuntimeError("旧版不支持已登记的新接入器，无法安全降级。")
    _replace(known)
