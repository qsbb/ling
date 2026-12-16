"""Keep unconfirmed group reply material out of the visible transcript."""

import sqlalchemy as sa
from alembic import op

revision = "0143_group_delivery"
down_revision = "0142_group_intentions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("messages", sa.Column("pending_group_delivery", sa.Text()))
    op.execute("""
        CREATE FUNCTION clear_pending_group_delivery() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            UPDATE messages SET pending_group_delivery = NULL
            WHERE window_id = OLD.window_id AND role = 'actor'
                AND (id = OLD.id OR (OLD.role = 'user' AND turn_id = OLD.turn_id))
                AND pending_group_delivery IS NOT NULL;
            RETURN NULL;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER clear_pending_group_delivery
        AFTER DELETE OR UPDATE OF retracted_at, recalled_at, memory_hidden_at
        ON messages FOR EACH ROW EXECUTE FUNCTION clear_pending_group_delivery()
    """)


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM messages WHERE pending_group_delivery IS NOT NULL)")):
        raise RuntimeError("尚有未确认的群聊分段，请先完成投递核对。")
    op.execute("DROP TRIGGER clear_pending_group_delivery ON messages")
    op.execute("DROP FUNCTION clear_pending_group_delivery()")
    op.drop_column("messages", "pending_group_delivery")
