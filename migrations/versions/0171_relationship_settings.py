"""Keep authored context independent from experiences and old candidate notes."""

from alembic import op

revision = "0171_relationship_settings"
down_revision = "0170_universal"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""CREATE TABLE relationship_settings (
        revision VARCHAR(64) PRIMARY KEY, actor_id VARCHAR(64) NOT NULL,
        subject_id VARCHAR(64) REFERENCES subjects(id) ON DELETE CASCADE,
        window_id VARCHAR(64) REFERENCES windows(id) ON DELETE CASCADE,
        channel VARCHAR(32), instance_id VARCHAR(16), group_ref VARCHAR(256), account_ref VARCHAR(128),
        relationship TEXT NOT NULL, impression TEXT NOT NULL, legacy JSON,
        CONSTRAINT ck_relationship_target CHECK ((subject_id IS NULL) <> (window_id IS NULL)),
        CONSTRAINT uq_relationship_person UNIQUE(actor_id, subject_id),
        CONSTRAINT uq_relationship_group UNIQUE(window_id))""")


def downgrade() -> None:
    # Never repopulate natural_person_profiles.actor_view. Older releases use
    # it to select contacts. Require an explicit export before discarding data.
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM relationship_settings) THEN
            RAISE EXCEPTION 'Export and clear relationship_settings before downgrade';
        END IF;
    END $$""")
    op.drop_table("relationship_settings")
