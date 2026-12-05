"""merge natural person private practice and worldbook

Revision ID: 0111_merge_parallel_features
Revises: 0110_natural_person_profile, 0110_private_practice, 0110_worldbook_scope
Create Date: 2026-12-03 18:22:40.144788
"""

from __future__ import annotations

revision = "0111_merge_parallel_features"
down_revision = (
    "0110_natural_person_profile",
    "0110_private_practice",
    "0110_worldbook_scope",
)
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
