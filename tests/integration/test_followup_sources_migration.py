"""A legacy wish can reread its source. A delivery attempt is never replayed."""

import asyncio

import pytest

from tests.integration.test_migrations import (
    _current_version,
    _execute,
    _fetch,
    _run_alembic,
    _temporary_database,
)


def test_reconsider_only_pending_legacy_topics_and_keep_attempts() -> None:
    with _temporary_database() as url:
        _run_alembic("upgrade", url, "0177_trial")
        asyncio.run(_execute(url, """
            INSERT INTO intents (id, actor_id, subject_id, window_id, kind, goal, rationale, source_kind,
                source_ref, state, handoff_ref, not_before, expires_at, dedupe_key, created_at, updated_at)
            SELECT id, 'a', 's', 'w', 'reach_out', '原目标', '原解释',
                   CASE WHEN id='activity' THEN 'activity' ELSE 'message' END,
                   'msg:source', CASE WHEN id='new' THEN 'open' ELSE 'handed_off' END,
                   CASE WHEN id<>'new' THEN 'opportunity:' || id END,
                   now(), now() + interval '1 day', id, now(), now()
            FROM unnest(ARRAY['new','candidate','ready','choice','writing','unknown','sent','activity']) AS id
        """))
        asyncio.run(_execute(url, """
            INSERT INTO proactive_opportunities (id, actor_id, subject_id, kind, target_window_id,
                reason_code, reason, source_event_id, state, expires_at, created_at, sent_at, source_consent_revision,
                visibility, reply_expected, draft_text, output_modality, delivery_operation_id)
            SELECT id, actor_id, subject_id, kind, window_id, 'intent_due', goal, 'intent:' || id,
                CASE WHEN id IN ('choice','writing') THEN 'drafting' WHEN id='ready' THEN 'bound_candidate'
                     WHEN id='sent' THEN 'sent' WHEN id='unknown' THEN 'uncertain' ELSE 'candidate' END,
                expires_at, created_at, CASE WHEN id='sent' THEN created_at END, 7, visibility, false,
                CASE WHEN id IN ('ready','unknown','sent') THEN '旧稿' END, 'voice',
                CASE WHEN id IN ('unknown','sent') THEN 'attempt' END
            FROM intents WHERE id<>'new'
        """))
        asyncio.run(_execute(url, """
            INSERT INTO proactive_draft_bindings (opportunity_id, claim_token, state, snapshot, updated_at)
            SELECT id, id, CASE WHEN id='ready' THEN 'ready' ELSE 'generating' END,
                   json_build_object('choosing',id='choice'), now()
            FROM intents WHERE id IN ('ready','choice','writing')
        """))
        _run_alembic("upgrade", url, "0178_followup")
        assert asyncio.run(_fetch(url, """
            SELECT id, source_ref, followup_sources, rationale FROM intents WHERE goal='' ORDER BY id
        """)) == [(key, "msg:source", None, None) for key in ("candidate", "choice", "new", "ready")]
        assert asyncio.run(_fetch(url, """
            SELECT id, state, reason, source_consent_revision, draft_text, output_modality, delivery_operation_id
            FROM proactive_opportunities ORDER BY id
        """)) == [
            ("activity", "candidate", "原目标", 7, None, "voice", None),
            ("candidate", "candidate", "", 7, None, "text", None),
            ("choice", "candidate", "", 7, None, "text", None),
            ("ready", "candidate", "", 7, None, "text", None),
            ("sent", "sent", "原目标", 7, "旧稿", "voice", "attempt"),
            ("unknown", "uncertain", "原目标", 7, "旧稿", "voice", "attempt"),
            ("writing", "drafting", "原目标", 7, None, "voice", None),
        ]
        assert asyncio.run(_fetch(url, "SELECT opportunity_id FROM proactive_draft_bindings")) == [("writing",)]
        asyncio.run(_execute(url, "UPDATE intents SET followup_sources=ARRAY['proof'] WHERE id='new'"))
        with pytest.raises(RuntimeError, match="核对其来源"):
            _run_alembic("downgrade", url, "0177_trial")
        assert _current_version(url) == "0178_followup"
        assert asyncio.run(_fetch(url, "SELECT followup_sources FROM intents WHERE id='new'")) == [(["proof"],)]
