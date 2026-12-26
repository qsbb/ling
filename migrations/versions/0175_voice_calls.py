"""Authorized voice versions, independent device consent and call delivery evidence."""

import sqlalchemy as sa
from alembic import op

revision = "0175_voice_calls"
down_revision = "0174_computer_use"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""CREATE TABLE call_voice_versions (
        id VARCHAR(64) NOT NULL,
        actor_id VARCHAR(64) NOT NULL,
        provider_id VARCHAR(64) NOT NULL,
        workspace VARCHAR(64) NOT NULL,
        target_model VARCHAR(96) NOT NULL,
        source_kind VARCHAR(12) NOT NULL,
        alias VARCHAR(64) NOT NULL,
        sealed_voice_id TEXT NOT NULL,
        verified_revision VARCHAR(100) NOT NULL,
        authorized_by VARCHAR(64) NOT NULL,
        created_at TIMESTAMP WITH TIME ZONE NOT NULL,
        previewed_at TIMESTAMP WITH TIME ZONE,
        revoked_at TIMESTAMP WITH TIME ZONE,
        PRIMARY KEY (id)
)""")
    op.execute("""CREATE INDEX ix_call_voice_versions_actor_id ON call_voice_versions (actor_id)""")
    op.execute("""CREATE TABLE device_call_grants (
        endpoint VARCHAR(64) NOT NULL,
        source VARCHAR(64),
        resource VARCHAR(96) NOT NULL,
        revision INTEGER NOT NULL,
        binding VARCHAR(64) NOT NULL,
        enabled BOOLEAN NOT NULL,
        captions BOOLEAN NOT NULL,
        PRIMARY KEY (endpoint),
        FOREIGN KEY(endpoint) REFERENCES universal_endpoints (id) ON DELETE CASCADE,
        FOREIGN KEY(source) REFERENCES windows (id) ON DELETE CASCADE
)""")
    op.execute("""CREATE INDEX ix_device_call_grants_source ON device_call_grants (source)""")
    op.execute("""CREATE TABLE voice_calls (
        id VARCHAR(64) NOT NULL,
        actor_id VARCHAR(64) NOT NULL,
        owner VARCHAR(64) NOT NULL,
        window_id VARCHAR(64),
        persona_id VARCHAR(64),
        voice_version VARCHAR(64) NOT NULL,
        endpoint VARCHAR(64),
        generation INTEGER,
        profile_ref VARCHAR(64) NOT NULL,
        identity_ref VARCHAR(64) NOT NULL,
        config_revision INTEGER NOT NULL,
        grant_revision INTEGER,
        purpose VARCHAR(12) NOT NULL,
        sample VARCHAR(12),
        mic BOOLEAN NOT NULL,
        captions BOOLEAN NOT NULL,
        request_id VARCHAR(128) NOT NULL,
        request_digest VARCHAR(64) NOT NULL,
        ticket_digest VARCHAR(64) NOT NULL,
        status VARCHAR(24) NOT NULL,
        reason VARCHAR(48) NOT NULL,
        created_at TIMESTAMP WITH TIME ZONE NOT NULL,
        expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
        connected_at TIMESTAMP WITH TIME ZONE,
        ended_at TIMESTAMP WITH TIME ZONE,
        asr_seconds BIGINT NOT NULL,
        tts_tokens BIGINT NOT NULL,
        unconfirmed_charges INTEGER NOT NULL,
        PRIMARY KEY (id),
        CONSTRAINT uq_voice_call_request UNIQUE (identity_ref, request_id),
        FOREIGN KEY(window_id) REFERENCES windows (id) ON DELETE CASCADE,
        FOREIGN KEY(voice_version) REFERENCES call_voice_versions (id)
)""")
    op.execute(
        """CREATE INDEX ix_voice_call_expiry ON voice_calls (expires_at) WHERE ended_at IS NULL"""
    )
    op.execute(
        """CREATE UNIQUE INDEX uq_voice_call_live ON voice_calls (window_id) WHERE ended_at IS NULL AND window_id IS NOT NULL"""
    )
    op.execute("""CREATE TABLE call_inputs (
        call_id VARCHAR(64) NOT NULL,
        input_id VARCHAR(64) NOT NULL,
        source VARCHAR(12) NOT NULL,
        turn_id VARCHAR(64) NOT NULL,
        attempt INTEGER NOT NULL,
        PRIMARY KEY (call_id, input_id),
        FOREIGN KEY(call_id) REFERENCES voice_calls (id) ON DELETE CASCADE
)""")
    op.execute("""CREATE INDEX ix_call_inputs_turn_id ON call_inputs (turn_id)""")
    op.execute("""CREATE TABLE call_outputs (
        call_id VARCHAR(64) NOT NULL,
        output_id BIGINT NOT NULL,
        kind VARCHAR(16) NOT NULL,
        input_id VARCHAR(64),
        listen_id VARCHAR(64),
        turn_id VARCHAR(64),
        attempt INTEGER,
        played_until BIGINT NOT NULL,
        confirmed_until BIGINT NOT NULL,
        state VARCHAR(16) NOT NULL,
        sealed_prefix TEXT NOT NULL,
        message_id VARCHAR(64),
        PRIMARY KEY (call_id, output_id),
        FOREIGN KEY(call_id) REFERENCES voice_calls (id) ON DELETE CASCADE
)""")


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM call_voice_versions UNION ALL SELECT 1 FROM device_call_grants)"
        )
    ):
        raise RuntimeError("已有通话声线或设备授权记录，请保留表回退应用，以免丢失授权和撤销记录。")
    for name in (
        "call_outputs",
        "call_inputs",
        "voice_calls",
        "device_call_grants",
        "call_voice_versions",
    ):
        op.drop_table(name)
