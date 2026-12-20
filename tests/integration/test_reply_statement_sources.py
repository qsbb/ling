"""An administrative history entry is not permission to show a withdrawn statement to a model."""

import json
from datetime import UTC, datetime

import pytest

from ling.domains.persona.self_canon import SELF_CANON_FILENAME, SelfCanonEntry, SelfCanonStore
from ling.infra.db import session_scope
from ling.infra.models import MemoryPurgeTombstone, Message, Turn, Window, utcnow
from ling.kernel.context import ContextCompiler
from tests.integration.conftest import read_sse
from tests.integration.test_audience_snapshot import _window
from tests.integration.test_turn_draft_effects import _answer
from tests.integration.test_turn_living_effects import ANSWER, CANON, INPUT
from tests.integration.test_turn_settlement import _facts

pytestmark = pytest.mark.w0_web


def test_private_source_survives_storage_but_not_public_json(tmp_path):
    initial = SelfCanonEntry(
        "old", "actor", "meal", "我吃了面", "reply", "subject_private", "owner", datetime.now(UTC),
    )
    path = tmp_path / SELF_CANON_FILENAME
    path.write_text(json.dumps({"schema_version": 1, "entries": [initial.to_dict()]}))
    store = SelfCanonStore(path)
    assert store.list_active("actor", subject_id="owner") == [initial]
    source = "msg_private_ref"
    entry = SelfCanonEntry.from_dict({
        **initial.to_dict(), "entry_id": "new", "statement": "我吃了米饭", "source_message_id": source,
    })
    store.add_entry(entry)
    latest = SelfCanonStore(path).list_active("actor", subject_id="owner")
    assert source in path.read_text()
    assert latest[0].source_message_id == source and latest[1].source_message_id is None
    assert source not in repr(latest) and source not in json.dumps(latest[0].to_dict())
    for invalid in (None, False, "", [], "x" * 65):
        with pytest.raises(ValueError):
            SelfCanonEntry.from_dict({**initial.to_dict(), "source_message_id": invalid})


@pytest.mark.parametrize("fault", [
    "recall", "input", "attempt", "group", "forgotten", "hidden", "crowded", "remove-input", "substitute",
])
async def test_next_request_rechecks_the_original_reply(logged_in, monkeypatch, fault):
    env = logged_in
    _answer(monkeypatch, ANSWER)
    wid = await _window(env)
    events = await read_sse(await env.client.post(
        f"/v1/sessions/{wid}/turns", json={"client_turn_id": "source", "text": INPUT},
    ))
    turn, source, replies, _ = await _facts(events[0][1]["turn_id"])
    reply, = replies
    response = await env.client.get("/v1/living/self-canon")
    assert response.status_code == 200 and CANON in response.text
    assert reply.id not in response.text and "source_message_id" not in response.text
    later = await _window(env)

    async def context():
        async with session_scope() as db:
            return await ContextCompiler(db, data_dir=env.settings.data_dir).compile(
                subject_id=env.subject_id, window_id=later, user_text="今天在做什么？",
            )

    current = await context()
    assert any(CANON in m.content for m in current.messages if m.role == "system")
    if fault == "crowded":
        from dataclasses import replace

        store = SelfCanonStore(env.settings.data_dir / SELF_CANON_FILENAME)
        valid, = store.list_active(env.settings.actor_id, subject_id=env.subject_id)
        # Two pages of newer entries whose private sources have disappeared.
        for index in range(16):
            store.add_entry(replace(
                valid, entry_id=f"invalid_{index}", statement=f"我喜欢失效饮料{index}",
                source_message_id=f"gone_{index}", created_at=utcnow(),
            ))
        assert len(store.list_active(env.settings.actor_id, subject_id=env.subject_id)) == 8
        current = await context()
        prompt = "\n".join(m.content for m in current.messages if m.role == "system")
        assert CANON in prompt and "失效饮料" not in prompt
        assert not any(ref.startswith("message:gone_") for ref in current.context_sources)
    async with session_scope() as db:
        if fault in {"recall", "crowded"}:
            (await db.get_one(Message, reply.id)).recalled_at = utcnow()
        if fault == "input":
            (await db.get_one(Message, source.id)).retracted_at = utcnow()
        if fault in {"remove-input", "substitute"}:
            await db.delete(await db.get_one(Message, source.id))
            if fault == "substitute":
                db.add(Message(
                    id="different-original", window_id=wid, role="user", sender_subject_id=env.subject_id,
                    text=source.text, turn_id=turn.id, sequence=source.sequence,
                ))
        if fault == "attempt":
            (await db.get_one(Turn, turn.id)).attempt += 1
        if fault == "group":
            (await db.get_one(Window, wid)).visibility = "group_scope"
        if fault == "forgotten":
            db.add(MemoryPurgeTombstone(
                id="purge", subject_id=env.subject_id, generation=1, state="done", requested_at=utcnow(),
            ))
        if fault == "hidden":
            (await db.get_one(Message, reply.id)).memory_hidden_at = utcnow()
    changed = await context()
    assert not any(CANON in m.content for m in changed.messages if m.role == "system")
    assert f"message:{reply.id}" in current.context_sources and f"message:{reply.id}" not in changed.context_sources
