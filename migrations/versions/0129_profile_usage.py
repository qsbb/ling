"""Keep daily profile counters on the existing provider usage row."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0129_profile_usage"
down_revision = "0128_merge_qq_persona"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Historical provider totals cannot be attributed to a particular profile.
    op.add_column(
        "provider_token_usage",
        sa.Column(
            "profile_usage",
            JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )


def downgrade() -> None:
    # Only the breakdown is lost. Daily provider limits still see all prior usage.
    op.drop_column("provider_token_usage", "profile_usage")
