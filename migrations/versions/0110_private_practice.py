"""Store explicit private one-shot study authorizations and note receipts."""
import sqlalchemy as sa
from alembic import op

revision = "0110_private_practice"
down_revision = "0109_memory_preference_values"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "private_practices",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("actor_id", sa.String(64), nullable=False),
        sa.Column("owner_id", sa.String(64), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("subject_id", sa.String(64), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("title", sa.String(80), nullable=False),
        sa.Column("timezone", sa.String(64), nullable=False),
        sa.Column("begins_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("scheduled_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("granted_at", sa.DateTime(timezone=True)),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("persona_id", sa.String(64)),
        sa.Column("persona_revision", sa.Integer()),
        sa.Column("sources", sa.JSON(), nullable=False),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("lease_token", sa.String(36)),
        sa.Column("error_code", sa.String(32)),
        sa.Column("artifact", sa.Text()),
        sa.Column("artifact_sha256", sa.String(64)),
    )
    op.create_index("ix_private_practices_owner", "private_practices", ["actor_id", "owner_id", "created_at"])


def downgrade() -> None:
    # Receipt deletion must be intentional; refuse destructive rollback of this feature.
    if op.get_bind().scalar(sa.text("SELECT EXISTS(SELECT 1 FROM private_practices)")):
        raise RuntimeError("Private practice tasks exist; remove them explicitly before downgrading")
    op.drop_table("private_practices")
