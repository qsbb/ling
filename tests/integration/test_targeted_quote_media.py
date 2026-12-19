import json

import pytest

from ling.domains.conversation.attachments import quoted_attachments
from ling.domains.conversation.service import ConversationService, ReplyReference
from ling.domains.media.service import MediaEvidenceService
from ling.infra.db import session_scope
from ling.infra.models import MediaEvidenceRow, Message, Window, utcnow
from ling.kernel.quote_media import prepare_media_quote
from tests.integration.test_onebot_loop import (
    GROUP,
    FakeOneBot,
    _bind,
    _event_body,
    _grant_inbound,
    _install,
    _post,
)

pytestmark = pytest.mark.w0_web


async def test_quoted_image_is_exact_and_revalidates_consent_recall(logged_in):
    fake = FakeOneBot()
    connector = _install(logged_in, fake)
    await _bind(logged_in)
    await _grant_inbound(logged_in)
    original = None
    for i in range(5):
        event = _event_body(
            message_type="group",
            group_id=int(GROUP),
            sub_type="normal",
            message_id=301 + i,
            message=[{"type": "image", "data": {"file": f"img{i}"}}],
        )
        resp = (await _post(logged_in, event)).json()
        assert resp["decision"] == "media_only"
        async with session_scope() as db:
            row = await db.get(MediaEvidenceRow, resp["media_evidence_ids"][0])
            row.description, row.description_origin = f"unique picture {i}", "model_inference"
            if i == 0:
                original = (resp["message_id"], row.window_id, row.actor_id)
    mid, window_id, actor = original
    ev = connector.normalize_inbound(
        json.loads(
            _event_body(
                message_type="group",
                group_id=int(GROUP),
                sub_type="normal",
                message_id=310,
                message="[CQ:reply,id=301][CQ:at,qq=10001]什么意思",
            )
        )
    )
    async with session_scope() as db:
        window = await db.get(Window, window_id)
        q = await ConversationService(db).quoted_message(window_id, "301")
        a = await quoted_attachments(
            db, actor_id=actor, window_id=window_id, message_id=mid, envelope=ev
        )
        ref = ReplyReference("301", q, attachments=a)

        async def run(addressed=True):
            return await prepare_media_quote(
                db,
                reference=ref,
                window=window,
                actor_id=actor,
                envelope=ev,
                addressed=addressed,
                connector=connector,
            )

        assert (await run(False)).attachments == ref.attachments
        assert "unique picture 0" not in [
            v.description
            for v in await MediaEvidenceService(db, actor_id=actor).described_in_window(
                window_id=window_id, limit=3
            )
        ]
        hit = (await run()).attachments[0]
        assert (
            hit.read_state == "readable"
            and "unique picture 0" in hit.excerpt
            and "推断" in hit.excerpt
        )
        # No actual image fetch or model call is necessary for cached target.
        assert not fake.sent
        await _grant_inbound(logged_in, granted=False)
        assert (await run()).attachments[0].excerpt == ""
        await _grant_inbound(logged_in)
        assert (await run()).attachments[0].excerpt == ""  # revoked revision not revived
        (await db.get(Message, mid)).retracted_at = utcnow()
        await db.flush()
        assert not (await run()).attachments


async def test_group_voice_matches_exact_part_and_ignores_draft_and_caption(logged_in):
    from ling.infra.asr_jobs import AsrJob

    fake = FakeOneBot()
    connector = _install(logged_in, fake)
    await _bind(logged_in)
    await _grant_inbound(logged_in)
    group = dict(message_type="group", group_id=int(GROUP), sub_type="normal")
    segments = [
        {"type": "record", "data": {"file": "audio1.silk"}},
        {"type": "record", "data": {"file": "audio2.silk"}},
    ]
    body = (await _post(logged_in, _event_body(message_id=400, message=segments, **group))).json()
    assert body["decision"] == "media_only" and len(body["media_evidence_ids"]) == 2
    ev = connector.normalize_inbound(
        json.loads(
            _event_body(
                message_id=401, message="[CQ:reply,id=400][CQ:at,qq=10001]说了什么", **group
            )
        )
    )
    async with session_scope() as db:
        mid = body["message_id"]
        msg = await db.get(Message, mid)
        window = await db.get(Window, msg.window_id)
        ref = ReplyReference(
            "400",
            await ConversationService(db).quoted_message(window.id, "400"),
            attachments=await quoted_attachments(
                db,
                actor_id=window.actor_id,
                window_id=window.id,
                message_id=mid,
                envelope=ev,
            ),
        )

        async def read():
            return await prepare_media_quote(
                db,
                reference=ref,
                window=window,
                actor_id=window.actor_id,
                envelope=ev,
                addressed=True,
                connector=connector,
            )

        assert [a.read_state for a in (await read()).attachments] == [
            "not_requested",
            "not_requested",
        ]
        job = AsrJob(
            id="asr_quote_test",
            window_id=window.id,
            subject_id=msg.sender_subject_id,
            actor_id=window.actor_id,
            request_key="q",
            fingerprint="x",
            source_message_id=mid,
            mode="draft",
            state="succeeded",
            payload={
                "audio": [{"evidence_id": e} for e in body["media_evidence_ids"]],
                "envelope": {
                    "connector_instance": ev.connector_instance,
                    "external_event_id": "10001:400",
                },
            },
            text="user caption not a transcript",
            result={"audio": [{"text": "first"}, {"text": "second"}]},
        )
        db.add(job)
        await db.flush()
        assert all(not a.excerpt for a in (await read()).attachments)
        job.mode = "send"
        await db.flush()
        assert [a.excerpt for a in (await read()).attachments] == [
            "语音转写：first",
            "语音转写：second",
        ]
        job.state = "running"
        await db.flush()
        assert [a.read_state for a in (await read()).attachments] == ["pending", "pending"]
        assert not fake.sent


async def test_forward_expands_its_own_id_only_when_enabled_and_video_state_scoped(
    logged_in, monkeypatch
):
    from dataclasses import replace

    from ling.infra.models import MediaReadJob

    connector = _install(logged_in, FakeOneBot())
    await _bind(logged_in)
    await _grant_inbound(logged_in)
    calls = []

    async def expand(ids, *, opened=False):
        calls.append(ids)
        return ["[合并转发记录(共1条):\n转发者：仅此预览\n]"]

    monkeypatch.setattr(connector, "_expand_forwards", expand)
    group = dict(message_type="group", group_id=int(GROUP), sub_type="normal")
    results = []
    for i, (kind, data) in enumerate(
        [("forward", {"id": "f123"}), ("video", {"file": "v.mp4"})], 610
    ):
        results.append(
            (
                await _post(
                    logged_in,
                    _event_body(message_id=i, message=[{"type": kind, "data": data}], **group),
                )
            ).json()
        )
    calls.clear()  # Ingress's existing expansion is distinct from this explicit quote.
    async with session_scope() as db:

        async def read(platform_id):
            ev = connector.normalize_inbound(
                json.loads(
                    _event_body(
                        message_id=630,
                        message=f"[CQ:reply,id={platform_id}][CQ:at,qq=10001]这是啥",
                        **group,
                    )
                )
            )
            src = (
                await db.scalar(
                    select(Message).where(Message.id == results[platform_id - 610]["message_id"])
                )
                if results[platform_id - 610]["message_id"]
                else None
            )
            if src is not None:
                w = await db.get(Window, src.window_id)
            else:
                # deferred normal forward uses no public message_id in older receipts
                w = await db.scalar(
                    select(Window).where(Window.connector_window_ref == ev.window_ref)
                )
            msg = await ConversationService(db).quoted_message(w.id, str(platform_id))
            ref = ReplyReference(
                str(platform_id),
                msg,
                attachments=await quoted_attachments(
                    db, actor_id=w.actor_id, window_id=w.id, message_id=msg.message_id, envelope=ev
                ),
            )
            return (
                await prepare_media_quote(
                    db,
                    reference=ref,
                    window=w,
                    actor_id=w.actor_id,
                    envelope=ev,
                    addressed=True,
                    connector=connector,
                )
            ).attachments[0]

        from sqlalchemy import select

        assert "仅此预览" in (await read(610)).excerpt and calls == [["f123"]]
        monkeypatch.setattr(
            connector, "_config", replace(connector._config, forward_parse_enabled=False)
        )
        assert not (await read(610)).excerpt and calls == [["f123"]]
        evidence = await db.get(MediaEvidenceRow, results[1]["media_evidence_ids"][0])
        job = MediaReadJob(
            call_id="call_quote_fixture",
            actor_id=evidence.actor_id,
            window_id=evidence.window_id,
            evidence_id="another-id",
            request_key="r",
            tool_version="v",
            state="pending",
        )
        db.add(job)
        await db.flush()
        assert (await read(611)).read_state == "not_requested"
        job.evidence_id = evidence.id
        await db.flush()
        v = await read(611)
        assert v.read_state == "pending" and "短号 " in v.display_name and not v.excerpt


async def test_new_market_emoji_describes_only_the_selected_target_once(logged_in, monkeypatch):
    from types import SimpleNamespace

    from sqlalchemy import select

    connector = _install(logged_in, FakeOneBot())
    await _bind(logged_in)
    await _grant_inbound(logged_in)
    group = dict(message_type="group", group_id=int(GROUP), sub_type="normal")
    for mid in (650, 651):
        result = await _post(
            logged_in,
            _event_body(
                message_id=mid,
                message=[
                    {
                        "type": "image",
                        "data": {
                            "file": f"emoji{mid}.gif",
                            "emoji_id": mid,
                            "emoji_package_id": 1,
                            "summary": "[打call]",
                        },
                    }
                ],
                **group,
            ),
        )
        assert result.json()["decision"] == "media_only"
    calls = []

    async def fake_fetch(ref):
        calls.append(ref)
        return b"\xff\xd8\xfffake-jpeg", "image/jpeg"

    class Router:
        async def stream(self, cfg, *, profile, messages, allow_fallback):
            assert profile == "perception.vision" and not allow_fallback
            assert any(m.images for m in messages)
            calls.append(profile)
            yield SimpleNamespace(delta="一只举旗的小兔。"), SimpleNamespace(error=None)

    class Reader:
        async def effective(self):
            return SimpleNamespace(
                test_mode=False,
                resolve_profile=lambda _: SimpleNamespace(usable=True, enabled=True),
            )

    monkeypatch.setattr(connector, "fetch_media", fake_fetch)
    ev = connector.normalize_inbound(
        json.loads(
            _event_body(message_id=655, message="[CQ:reply,id=650][CQ:at,qq=10001]看一下", **group)
        )
    )
    async with session_scope() as db:
        w = await db.scalar(select(Window).where(Window.connector_window_ref == ev.window_ref))
        msg = await ConversationService(db).quoted_message(w.id, "650")
        ref = ReplyReference(
            "650",
            msg,
            attachments=await quoted_attachments(
                db, actor_id=w.actor_id, window_id=w.id, message_id=msg.message_id, envelope=ev
            ),
        )
        opts = dict(
            reference=ref,
            window=w,
            actor_id=w.actor_id,
            envelope=ev,
            connector=connector,
            router=Router(),
            config_reader=Reader(),
        )
        assert (
            not (await prepare_media_quote(db, **opts, addressed=False)).attachments[0].excerpt
            and not calls
        )
        for _ in range(2):
            item = (await prepare_media_quote(db, **opts, addressed=True)).attachments[0]
            assert item.kind == "emoji" and "举旗的小兔" in item.excerpt
        assert calls == ["emoji650.gif", "perception.vision"]
        other = await db.scalar(
            select(MediaEvidenceRow).where(MediaEvidenceRow.media_ref == "emoji651.gif")
        )
        assert other.description is None
