"""Borrow one witnessed fragment in an owner-selected Web turn, then forget the borrowing."""

import uuid

import pytest
from sqlalchemy import select

from ling.domains.awareness.service import AwarenessService, IsolationMode
from ling.domains.consent.service import ConsentService
from ling.infra.db import session_scope
from ling.infra.models import Message, OutboxEvent, WindowDialogueOverride
from ling.infra.video_library import VideoReview
from ling.kernel import video_review
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration.test_video_library import BILI, BV, SHORT, photos
from tests.integration.test_video_sessions import Playback

NOTE = "蓝色的街角。"
ECHO = "我记得那个画面有点蓝。"
QUESTION = "说说你对这一段的印象？"


async def prepare(env, monkeypatch, *, local=False):
    player = Playback(env, monkeypatch)
    client = env.client
    if local:
        async with session_scope() as db:
            await ConsentService(db).grant(subject_id=env.subject_id, scope="media.inbound")
            await ConsentService(db).grant(subject_id=env.subject_id, scope="media_upload")
        response = await client.post(
            SHORT + "/local", data={"title": "窗外", "authorized": "true", "message": "私下附言"}, files=list(photos()),
        )
        item = response.json()["item_id"]
        await player.start("local", item, platform=SHORT)
        await player.advance(0, "album", 1)
        platform = SHORT
    else:
        (item,) = await player.enqueue([BV + "?p=2"])
        await player.start("read", item)
        await player.advance(0, "frames", 1)
        platform = BILI
    await player.advance(1, "finish")
    entry = (await client.get(platform + "/items/" + item)).json()
    observation = entry["history"][0]
    assert observation["can_review"]
    window = (await client.post("/v1/sessions", json={"title": "画室"})).json()["session_id"]
    return window, entry["item"], observation["id"]


def intercept(env, monkeypatch, interrupt=None):
    router = env.app.state.router
    original = router.stream
    sent = []

    async def stream(config, *, profile, messages, **kw):
        text = "\n".join(m.content for m in messages)
        sent.append(text)
        if NOTE in text:
            assert not kw["allow_fallback"] and not kw.get("tools")
            yield ModelChunk(delta=ECHO), StreamOutcome(text=ECHO, delivered_any=True)
            if interrupt:
                await interrupt()
            yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=ECHO, delivered_any=True)
            return
        async for value in original(config, profile=profile, messages=messages, **kw):
            yield value

    monkeypatch.setattr(router, "stream", stream)
    return sent


async def send(client, window, observation=None, *, key=None):
    body = {"client_turn_id": key or str(uuid.uuid4()), "text": QUESTION}
    if observation:
        body["video_observation_id"] = observation
    return await client.post(f"/v1/sessions/{window}/turns", json=body)


async def test_one_private_turn_no_prefetch_no_later_recall(logged_in, monkeypatch):
    env, client = logged_in, logged_in.client
    window, item, oid = await prepare(env, monkeypatch)
    sibling = (await client.post("/v1/sessions", json={"title": "另一个窗口"})).json()["session_id"]
    sent = intercept(env, monkeypatch)
    preview = await client.get(BILI + "/reviews/" + oid)
    assert preview.status_code == 200, preview.text
    assert window in {w["id"] for w in preview.json()["windows"]}
    assert "私下附言" not in preview.text and not sent
    assert (await client.get(SHORT + "/reviews/" + oid)).status_code == 404
    response = await send(client, window, oid, key="one")
    assert response.status_code == 200, response.text
    assert ECHO in response.text and "event: delta" not in response.text, response.text
    prompts = [s for s in sent if NOTE in s]
    assert len(prompts) == 1 and "调色" in prompts[0] and "6000" in prompts[0]
    assert not any("私下附言" in p or "samples_ms" in p or "digest" in p for p in sent)
    async with session_scope() as db:
        reply = await db.scalar(select(Message).where(Message.window_id == window, Message.text == ECHO))
        assert reply and reply.memory_hidden_at is not None
        assert not await db.scalar(select(OutboxEvent.id).where(
            OutboxEvent.payload["turn_id"].as_string() == reply.turn_id,
        ))
        assert not await video_review.selected(db, turn_id=reply.turn_id, window_id=sibling, subject=env.subject_id)
        assert not await video_review.selected(db, turn_id=reply.turn_id, window_id=window, subject="somebody-else")
        assert not await video_review.selected(db, turn_id=reply.turn_id, window_id=window,
                                               subject=env.subject_id, persona="other")
    sent.clear()
    await send(client, window, oid, key="one")
    assert not sent
    for target in (sibling, window):
        normal = await send(client, target)
        assert normal.status_code == 200
    assert sent and all(NOTE not in p and ECHO not in p for p in sent)
    assert ECHO in (await client.get(f"/v1/sessions/{window}/messages")).text
    removed = await client.post(BILI + "/items/" + item["id"], json={"action": "remove", "revision": item["revision"]})
    assert removed.status_code == 200
    async with session_scope() as db:
        assert not await db.scalar(select(VideoReview.turn_id))
    assert (await send(client, window, oid)).status_code == 409


@pytest.mark.parametrize("change", ["revoke", "remove", "seal", "persona"])
async def test_withdrawal_before_display_discards_the_reply(logged_in, monkeypatch, change):
    env, client = logged_in, logged_in.client
    window, item, oid = await prepare(env, monkeypatch, local=change == "revoke")
    done = []

    async def interrupt():
        if change == "remove":
            result = await client.post(BILI + "/items/" + item["id"], json={
                "action": "remove", "revision": item["revision"],
            })
            assert result.status_code == 200
        else:
            async with session_scope() as db:
                if change == "revoke":
                    await ConsentService(db).revoke(subject_id=env.subject_id, scope="media.inbound")
                elif change == "seal":
                    await AwarenessService(db).set_mode(env.subject_id, IsolationMode.sealed)
                else:
                    db.add(WindowDialogueOverride(
                        window_id=window, revision=1, overrides={"persona_id": None}, updated_by="fixture",
                    ))
        done.append(change)

    sent = intercept(env, monkeypatch, interrupt)
    response = await send(client, window, oid)
    assert done == [change] and any(NOTE in p for p in sent), response.text
    assert ECHO not in response.text and "event: delta" not in response.text
    assert ECHO not in (await client.get(f"/v1/sessions/{window}/messages")).text
    assert (await send(client, window, oid)).status_code == 409
    preview = await client.get((SHORT if change == "revoke" else BILI) + "/reviews/" + oid)
    if change == "persona":
        assert window not in {w["id"] for w in preview.json()["windows"]}
    else:
        assert preview.status_code == 409 and NOTE not in preview.text
