"""Join the voice call and video review histories without rewriting either schema."""

revision = "0186_merge_voice_video"
down_revision = ("0185_video_review", "0175_voice_calls")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
