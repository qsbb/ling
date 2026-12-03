"""Merge the calendar, inheritance and disclosure revisions."""

revision = "0108_next_life"
down_revision = ("0107_life_calendar", "0107_role_inheritance", "0107_chat_disclosure")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """No additional schema changes at the merge point."""


def downgrade() -> None:
    """No additional schema changes at the merge point."""
