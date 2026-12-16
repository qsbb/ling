"""Exercise the real PostgreSQL additive chain, including a rollback with an old uncertain operation."""

from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.ext.asyncio import create_async_engine

from tests.integration.test_voice_projection_migration_acceptance import TEST_DB_URL, _scripts


@pytest.mark.asyncio
async def test_legacy_unknown_not_granted_or_replayed_across_upgrade_downgrade():
    schema = "qq_contract_mig_" + uuid4().hex[:12]
    bootstrap = create_async_engine(TEST_DB_URL)
    engine = create_async_engine(
        TEST_DB_URL, connect_args={"server_settings": {"search_path": schema}}
    )
    try:
        async with bootstrap.begin() as conn:
            await conn.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
        async with engine.begin() as conn:

            def migrate(connection):
                scripts = _scripts()
                head = scripts.get_current_head()
                assert head == "0142_actor_read_sequence"
                assert scripts.get_revision(head).down_revision == "0141_solitude"
                assert scripts.get_revision("0141_solitude").down_revision == "0140_persona_typing"
                assert scripts.get_revision("0140_persona_typing").down_revision == "0139_diagnostics"
                assert scripts.get_revision("0139_diagnostics").down_revision == "0138_onebot_effects"
                assert scripts.get_revision("0138_onebot_effects").down_revision == "0137_autonomy_defaults"
                assert scripts.get_revision("0137_autonomy_defaults").down_revision == "0136_model_calls"
                assert scripts.get_revision("0136_model_calls").down_revision == "0135_speech_window"
                assert scripts.get_revision("0135_speech_window").down_revision == "0134_speech_scopes"
                assert scripts.get_revision("0134_speech_scopes").down_revision == "0133_window_tool_limits"
                assert scripts.get_revision("0133_window_tool_limits").down_revision == "0132_onebot_intake"
                assert scripts.get_revision("0132_onebot_intake").down_revision == "0131_speech_endpoint"
                assert scripts.get_revision("0131_speech_endpoint").down_revision == "0130_console_operations"
                assert scripts.get_revision("0130_console_operations").down_revision == "0129_profile_usage"
                assert scripts.get_revision("0129_profile_usage").down_revision == "0128_merge_qq_persona"
                assert set(scripts.get_revision("0128_merge_qq_persona").down_revision) == {
                    "0127_qq_bound_references", "0126_persona_profile",
                }

                def query(sql):
                    return connection.execute(sa.text(sql)).scalar()

                with Operations.context(MigrationContext.configure(connection)):
                    for rev in reversed(
                        list(
                            scripts.walk_revisions(
                                base="base", head="0125_window_read_observations"
                            )
                        )
                    ):
                        rev.module.upgrade()
                    connection.execute(
                        sa.text("""INSERT INTO operations (id,kind,actor_id,state,payload,created_at,updated_at)
                        VALUES ('legacy','legacy.send','synthetic','uncertain','{}',now(),now())""")
                    )
                    for passno in range(2):
                        for rev in ("0126_bound_tool_grants", "0127_qq_bound_references"):
                            scripts.get_revision(rev).module.upgrade()
                        assert (
                            query("SELECT state FROM operations WHERE id='legacy'") == "uncertain"
                        )
                        assert (
                            query("SELECT count(*) FROM windows WHERE tool_grants IS NOT NULL") == 0
                        )
                        assert (
                            query("SELECT count(*) FROM desktop_devices WHERE qq_grant IS NOT NULL")
                            == 0
                        )
                        assert (
                            query(
                                "SELECT count(*) FROM outbox_events WHERE topic='qq.action.reserved'"
                            )
                            == 0
                        )
                        if passno == 0:
                            for rev in ("0127_qq_bound_references", "0126_bound_tool_grants"):
                                scripts.get_revision(rev).module.downgrade()
                            assert query("SELECT count(*) FROM operations") == 1
                        else:
                            connection.execute(
                                sa.text("""
                                INSERT INTO operations (id,kind,actor_id,state,payload,created_at,updated_at)
                                VALUES ('new','qq.capability','synthetic','unknown','{}',now(),now())
                            """)
                            )
                            with pytest.raises(RuntimeError, match="保留新增字段"):
                                scripts.get_revision("0126_bound_tool_grants").module.downgrade()
                            assert query("SELECT state FROM operations WHERE id='new'") == "unknown"

                    connection.execute(sa.text("""
                        INSERT INTO subjects (id, display_name, proof_level, created_at, updated_at)
                        VALUES ('owner', 'demo', 'admin', now(), now())
                    """))
                    connection.execute(sa.text("""
                        INSERT INTO onebot_recovery_receivers
                            (actor_id, instance_id, owner_subject_id, account_digest, epoch, updated_at)
                        VALUES ('fixture', 'default', 'owner', 'digest', 3, now())
                    """))
                    limits = scripts.get_revision("0133_window_tool_limits").module
                    limits.upgrade()
                    limits.downgrade()
                    limits.upgrade()
                    connection.execute(sa.text("""
                        INSERT INTO windows (id, actor_id, persona_id, subject_id, title, channel, visibility, archived,
                            message_count, created_at, updated_at, origin_status)
                        VALUES ('win','fixture','ling','owner','test','web','subject_private',false,
                            0,now(),now(),'not_applicable')
                    """))
                    assert query("SELECT external_tools_paused FROM windows WHERE id='win'") is False
                    assert query("SELECT external_tools_revision FROM windows WHERE id='win'") == 0
                    connection.execute(sa.text("UPDATE windows SET external_tools_revision=2"))
                    with pytest.raises(RuntimeError, match="会话联网限制"):
                        limits.downgrade()
                    intake = scripts.get_revision("0132_onebot_intake").module
                    intake.upgrade()
                    assert query("SELECT intake_enabled FROM onebot_recovery_receivers") is None
                    assert query("SELECT intake_revision FROM onebot_recovery_receivers") == 0
                    intake.downgrade()
                    assert query("SELECT epoch FROM onebot_recovery_receivers") == 3
                    intake.upgrade()
                    connection.execute(sa.text("UPDATE onebot_recovery_receivers SET intake_enabled=false"))
                    with pytest.raises(RuntimeError, match="群消息接收权限"):
                        intake.downgrade()
                    assert query("SELECT intake_enabled FROM onebot_recovery_receivers") is False
                    scripts.get_revision("0130_console_operations").module.upgrade()
                    connection.execute(sa.text("INSERT INTO console_events(levelno, payload) VALUES(30, '{}')"))
                    diagnostics = scripts.get_revision("0139_diagnostics").module
                    diagnostics.upgrade()
                    assert query("SELECT owner_only FROM console_events") is False
                    connection.execute(sa.text(
                        "INSERT INTO console_events(levelno, payload, owner_only) VALUES(40, '{}', true)"
                    ))
                    diagnostics.downgrade()
                    assert query("SELECT count(*) FROM console_events") == 1
                    assert query("SELECT levelno FROM console_events") == 30
                    diagnostics.upgrade()
                    assert query("SELECT state FROM operations WHERE id='legacy'") == "uncertain"

                    connection.execute(sa.text("""
                        INSERT INTO personas (id, revision, name, display_name, system_prompt,
                            traits, boundaries, published, created_at, updated_at)
                        VALUES ('old', 7, 'old', 'demo', 'prior', '{}', '[]', true, now(), now())
                    """))
                    typing = scripts.get_revision("0140_persona_typing").module
                    typing.upgrade()
                    assert query("SELECT typing_chars_per_second FROM personas WHERE id='old'") == 10
                    connection.execute(sa.text("UPDATE personas SET typing_chars_per_second=2.5 WHERE id='old'"))
                    with pytest.raises(sa.exc.IntegrityError), connection.begin_nested():
                        connection.execute(sa.text("UPDATE personas SET typing_chars_per_second=0 WHERE id='old'"))
                    assert query("SELECT typing_chars_per_second FROM personas WHERE id='old'") == 2.5
                    typing.downgrade()
                    assert query("SELECT system_prompt FROM personas WHERE id='old'") == "prior"
                    typing.upgrade()
                    assert query("SELECT revision FROM personas WHERE id='old'") == 7
                    assert query("SELECT typing_chars_per_second FROM personas WHERE id='old'") == 10

                    solitude = scripts.get_revision("0141_solitude").module
                    solitude.upgrade()
                    assert query("SELECT count(*) FROM solitude_reflections") == 0
                    solitude.downgrade()
                    solitude.upgrade()
                    connection.execute(sa.text("""
                        INSERT INTO solitude_reflections (activity_id, actor_id, persona_id, kind, text, sources, created_at)
                        VALUES ('activity','fixture','old','question','未决问题','{}',now())
                    """))
                    with pytest.raises(RuntimeError, match="独处反思"):
                        solitude.downgrade()
                    assert query("SELECT text FROM solitude_reflections") == "未决问题"

                    connection.execute(sa.text("UPDATE windows SET last_read_sequence=7 WHERE id='win'"))
                    opens = scripts.get_revision("0142_actor_read_sequence").module
                    opens.upgrade()
                    assert query("SELECT actor_read_sequence FROM windows WHERE id='win'") is None
                    connection.execute(sa.text("UPDATE windows SET actor_read_sequence=3 WHERE id='win'"))
                    opens.downgrade()
                    assert query("SELECT last_read_sequence FROM windows WHERE id='win'") == 7
                    opens.upgrade()
                    assert query("SELECT actor_read_sequence FROM windows WHERE id='win'") is None

                    effects = scripts.get_revision("0138_onebot_effects").module
                    effects.upgrade()
                    effects.downgrade()
                    effects.upgrade()
                    connection.execute(sa.text("""
                        INSERT INTO onebot_effect_attempts
                            (effect_key, binding, operation_id, generation, claim, state, updated_at)
                        VALUES ('key','binding','op',1,'claim','unknown',now())
                    """))
                    with pytest.raises(RuntimeError, match="发送结果未知"):
                        effects.downgrade()
                    assert query("SELECT state FROM onebot_effect_attempts") == "unknown"

            await conn.run_sync(migrate)
    finally:
        await engine.dispose()
        async with bootstrap.begin() as conn:
            await conn.execute(sa.text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await bootstrap.dispose()
