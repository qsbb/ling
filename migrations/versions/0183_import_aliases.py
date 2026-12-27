"""Remember proven cross-plugin source identities without duplicating the text."""

import sqlalchemy as sa
from alembic import op

revision = "0183_import_aliases"
down_revision = "0182_archive_gists"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "memory_import_aliases",
        sa.Column("alias_key", sa.String(64), primary_key=True),
        sa.Column("source_key", sa.String(64), nullable=False),
    )
    op.create_index("ix_memory_import_aliases_source", "memory_import_aliases", ["source_key"])


def downgrade() -> None:
    db = op.get_bind()
    db.execute(sa.text("LOCK TABLE memory_import_aliases IN ACCESS EXCLUSIVE MODE"))
    if db.scalar(sa.text("SELECT EXISTS (SELECT 1 FROM memory_import_aliases)")):
        raise RuntimeError("存在跨插件的同源记录。旧版本不能同步遗忘副本，请保留当前结构或恢复升级前备份。")
    op.drop_table("memory_import_aliases")
