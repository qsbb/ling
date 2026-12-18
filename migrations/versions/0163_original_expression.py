"""Original expressions explicitly available to one authorized private contact."""

import sqlalchemy as sa
from alembic import op

revision = "0163_original_expression"
down_revision = "0162_life_motives"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agenda_original_expressions",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("actor_id", sa.String(64), nullable=False),
        sa.Column("subject_id", sa.String(64), nullable=False),
        sa.Column("window_id", sa.String(64), sa.ForeignKey("windows.id", ondelete="CASCADE"), nullable=False),
        sa.Column("approved_text", sa.Text(), nullable=False),
        sa.Column("origin_key", sa.String(64), nullable=False),
        sa.Column("content_digest", sa.String(64), nullable=False),
        sa.Column("consent_revision", sa.Integer(), nullable=False),
        sa.Column("target_fingerprint", sa.String(64), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("expires_at > starts_at", name="ck_agenda_original_expression_interval"),
    )
    op.create_index(
        "ix_agenda_original_expression_route", "agenda_original_expressions",
        ["actor_id", "window_id", "expires_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_agenda_original_expression_route", table_name="agenda_original_expressions")
    op.drop_table("agenda_original_expressions")
