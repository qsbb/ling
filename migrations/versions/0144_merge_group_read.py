"""Join actor read positions and group participation without rewriting either upgrade path."""

revision = "0144_merge_group_read"
down_revision = ("0142_actor_read_sequence", "0143_group_delivery")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
