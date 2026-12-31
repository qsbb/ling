"""Compare upgrades to the independent release schema on disposable PostgreSQL databases."""

import asyncio
import json

import pytest
from alembic.script import ScriptDirectory
from deploy.update import git_chain
from deploy.update import git_schema as schema
from sqlalchemy.engine import make_url

from tests.integration.test_migrations import PROJECT_ROOT, _execute, _fetch, _fresh_db_at

FOLDER = PROJECT_ROOT / "migrations/versions"
PROFILE = json.loads(git_chain.PROFILE.read_bytes())


def _facts(url):
    return json.loads(asyncio.run(_fetch(url, schema.FACTS))[0][0])


def _steps(start):
    path = PROFILE["paths"][start]
    return [
        {"revision": rev, **({"previous": start} if i == 0 else {})} for i, rev in enumerate(path)
    ]


def _run(url, before, *, graph=PROFILE, expected=None, steps=None):
    return asyncio.run(
        schema.migrate_chain(
            url,
            before["cluster"],
            make_url(url).database,
            FOLDER,
            steps if steps is not None else _steps(before["heads"][0]),
            before["shape"],
            expected,
            graph,
        )
    )


def test_reviewed_paths_match_actual_alembic_execution():
    assert schema.graph_digest(FOLDER) == PROFILE["digest"]
    directory = ScriptDirectory(str(FOLDER.parent))
    assert directory.get_heads() == [PROFILE["head"]]
    for start, steps in PROFILE["paths"].items():
        assert steps == [s.revision.revision for s in directory._upgrade_revs("head", start)]


@pytest.mark.parametrize(
    ("prefix", "count"),
    [("0171", 28), ("0173", 26), ("0175", 24), ("0185", 15), ("0186", 13), ("0187", 12),
     ("0196", 3), ("0197", 2), ("0198", 1)],
)
def test_both_branches_reach_clean_schema_without_replaying(prefix, count):
    start = next(rev for rev in PROFILE["paths"] if rev.startswith(prefix))
    with _fresh_db_at(start) as url:
        before = _facts(url)
        assert len(_steps(start)) == count
        shape = _run(url, before)
        assert shape in (PROFILE["shape"], PROFILE["shape_with_btree_gist"])
        assert _facts(url)["heads"] == [PROFILE["head"]]
        assert asyncio.run(_fetch(url, """
            SELECT is_nullable, column_default FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = 'presence_states' AND column_name = 'energy'
        """)) == [("YES", None)]
        assert asyncio.run(_fetch(url, """
            SELECT data_type, is_nullable FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = 'life_motives' AND column_name = 'prior_sources'
        """)) == [("json", "YES")]
        assert asyncio.run(
            _fetch(
                url,
                """
            SELECT to_regclass('public.call_voice_versions') IS NOT NULL,
                   to_regclass('public.video_reviews') IS NOT NULL
        """,
            )
        ) == [(True, True)]
        with pytest.raises(ValueError, match="database mismatch"):
            _run(url, before)


def test_wrong_history_and_wrong_postconditions_are_atomic():
    with _fresh_db_at("0173_intention_window") as url:

        def execute(sql):
            asyncio.run(_execute(url, sql))

        execute("""INSERT INTO commitments
            (id,actor_id,subject_id,text,due_at,timezone,state,source_event_ids,created_at,updated_at)
            SELECT s,'role','audience','private',now()-interval '5 minutes','UTC',s,'[]',now(),now()
            FROM unnest(ARRAY['active','cancelled','uncertain','delivered','missed']) s""")
        execute("""INSERT INTO intents (id,actor_id,subject_id,window_id,kind,goal,rationale,source_kind,
            source_ref,state,handoff_ref,not_before,expires_at,dedupe_key,created_at,updated_at)
            SELECT k,'role','audience','window','reach_out','goal','legacy','message','source',
                   'handed_off',k,now(),now()+interval '1 hour',k,now(),now()
            FROM unnest(ARRAY['candidate','uncertain']) k""")
        execute("""INSERT INTO proactive_opportunities
            (id,actor_id,subject_id,kind,target_window_id,reason_code,reason,source_event_id,state,
             expires_at,created_at,source_consent_revision,visibility,reply_expected,draft_text,
             output_modality,delivery_operation_id)
            SELECT id,actor_id,subject_id,kind,window_id,'intent_due',goal,'intent:'||id,id,
                   expires_at,created_at,1,visibility,false,'draft','text',
                   CASE WHEN id='uncertain' THEN 'already-tried' END FROM intents""")
        execute("CREATE TABLE unrelated_local_table (id int)")
        before = _facts(url)
        steps = _steps(before["heads"][0])
        for changes, why in [
            (dict(graph={**PROFILE, "digest": "0" * 64}), "history"),
            (dict(steps=steps[:1] + steps[2:]), "path"),
            (dict(expected="0" * 64), "rehearsal"),
        ]:
            with pytest.raises(ValueError, match=why):
                _run(url, before, **changes)
            assert _facts(url) == before
        execute("""CREATE FUNCTION bad_recipient() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN NEW.subject_id := 'other'; RETURN NEW; END $$""")
        execute("""CREATE TRIGGER wrong BEFORE INSERT ON outbox_events FOR EACH ROW
                   EXECUTE FUNCTION bad_recipient()""")
        with pytest.raises(ValueError, match="reminder"):
            _run(url, before)
        assert _facts(url) == before
        execute("DROP TRIGGER wrong ON outbox_events")
        assert _run(url, before) != PROFILE["shape"]  # unrelated table is retained
        assert asyncio.run(
            _fetch(
                url,
                """
            SELECT c.state,e.subject_id,e.available_at=c.due_at FROM commitments c
            JOIN outbox_events e ON c.reminder_event_id=e.id
        """,
            )
        ) == [("active", "audience", True)]
        assert asyncio.run(
            _fetch(
                url,
                """
            SELECT id,draft_text,delivery_operation_id FROM proactive_opportunities ORDER BY id
        """,
            )
        ) == [("candidate", None, None), ("uncertain", "draft", "already-tried")]


def test_early_0179_cannot_pass_by_matching_its_own_rehearsal():
    with _fresh_db_at("0179_schedule_rules") as url:
        asyncio.run(
            _execute(url, "ALTER TABLE schedule_segments DROP COLUMN anchor_source_key CASCADE")
        )
        before = _facts(url)
        with pytest.raises(ValueError, match="clean installation"):
            _run(url, before)
        assert _facts(url) == before
