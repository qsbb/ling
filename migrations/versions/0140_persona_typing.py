"""Store each persona's typing speed, including a default for existing rows."""

import sqlalchemy as sa
from alembic import op

revision = "0140_persona_typing"
down_revision = "0139_diagnostics"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "personas",
        sa.Column("typing_chars_per_second", sa.Float(), nullable=False, server_default="10"),
    )
    op.create_check_constraint(
        "ck_personas_typing_speed", "personas", "typing_chars_per_second BETWEEN 0.1 AND 100"
    )


def downgrade() -> None:
    op.drop_constraint("ck_personas_typing_speed", "personas", type_="check")
    op.drop_column("personas", "typing_chars_per_second")
