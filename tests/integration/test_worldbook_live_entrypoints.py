"""Audit HTTP and OneBot delivery, with synthetic models, source and account only."""
import json
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from ling.domains.awareness.service import AwarenessService, IsolationMode
from ling.domains.identity.service import IdentityService
from ling.infra.db import session_scope
from ling.infra.models import (
    AgendaPlanRow,
    CommitmentRow,
    ScheduleIntentionRow,
    Subject,
    Turn,
    Window,
)
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration.test_chat_disclosure import _set
from tests.integration.test_memory_pipeline import _send
from tests.integration.test_onebot_loop import (
    GROUP,
    FakeOneBot,
    _bind,
    _event_body,
    _install,
    _post,
    _prompt_for,
)

ROOT = "/v1/role-inheritance"
KEY = "白塔门"
KNOWN = "雾天亮三盏靛灯"
RIVAL = "从不点灯，只留铜风铃"
HIDDEN = "夹墙暗格藏有珍珠鸟名簿"
PLOT = "假设周末把白塔门搬去月球"
RAW = "原文编号 123F"
pytestmark = pytest.mark.w0_web


async def _model(env, monkeypatch):
    orig = env.app.state.router.stream
    seen = []

    async def model(cfg, *, profile, messages, **kw):
        content = messages[-1].content
        try:
            args = json.loads(content)
        except (ValueError, TypeError):
            args = None
        if isinstance(args, dict) and "spans" in args:
            assert not kw.get("tools") and not kw.get("allow_fallback")
            span = args["spans"][0]
            summary = RIVAL if RIVAL in span["text"] else KNOWN

            def claim(kind, text, quote, keys=(), aware=True):
                return dict(kind=kind, text=text, people=["k"] if aware else [],
                            known_by=["k"] if aware else [], awareness="witnessed" if aware else "narrator_only",
                            strength="explicit", evidence=[dict(span_id=span["span_id"], quote=quote)],
                            keys=list(keys))

            people = [dict(id="k", label="Kokona", role="focus",
                           evidence=[dict(span_id=span["span_id"], quote="Kokona")])]
            claims = [
                claim("worldbook", summary, RAW, [KEY]),
                claim("worldbook", HIDDEN, HIDDEN, [KEY], False),
                claim("plot", PLOT, PLOT, aware=False),
                claim("style", "从亲眼见过的事说起", "Kokona"),
            ]
            answer = json.dumps(dict(people=people, claims=claims), ensure_ascii=False)
        elif len(messages) == 3 and "可用角色资料（JSON）" in messages[1].content:
            seen.append((profile, "\n".join(m.content for m in messages), ""))
            answer = "（沉默）"
        elif isinstance(args, dict) and "archive" in args:
            seen.append((profile, args, messages[0].content))
            answer = "好。"
        else:
            seen.append((profile, "\n".join(m.content for m in messages), ""))
            async for item in orig(cfg, profile=profile, messages=messages, **kw):
                yield item
            return
        yield ModelChunk(delta=answer), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=answer)

    monkeypatch.setattr(env.app.state.router, "stream", model)
    return seen


async def _archive(client, summary=KNOWN):
    base_r = await client.post("/v1/personas", json={
        "display_name": "隔离基准", "system_prompt": "简短自然回应，不用无关设定。",
    })
    assert base_r.status_code == 201, base_r.text
    base = base_r.json()["persona_id"]
    assert (await client.post(f"/v1/personas/{base}/activate")).status_code == 200
    model = (await client.get(ROOT + "/model")).json()
    result = await client.post(ROOT + "/analyze", json={
        "base_persona_id": base, "source_text": f"{RAW}：Kokona 知道{KEY}{summary}。作者私密：{HIDDEN}。备选分支：{PLOT}。",
        "display_name": "Kokona", "focus": "Kokona", "model_ref": model["model_ref"],
        "documents": [{"first_line": 1, "label": "设定册.md"}],
    })
    assert result.status_code == 200, result.text
    draft = result.json()
    assert draft["persona_id"] is None and all(not c["accepted"] for c in draft["draft"]["claims"])
    proof = draft["draft"]["claims"][0]["evidence"][0]
    assert (proof["document"], proof["document_line"], proof["quote"]) == ("设定册.md", 1, RAW)
    assert (await _trial(client, draft, KEY)).status_code == 409
    path = ROOT + "/" + draft["id"]
    reviewed = await client.patch(path, json={
        "revision": draft["revision"], "display_name": "Kokona", "people": [],
        "claims": [dict(id=c["id"], text=c["text"], accepted=True) for c in draft["draft"]["claims"]],
    })
    assert reviewed.status_code == 200, reviewed.text
    version = reviewed.json()
    committed = await client.post(path + "/commit", json={
        "revision": version["revision"], "review_ref": version["review_ref"],
    })
    assert committed.status_code == 200, committed.text
    assert (await client.get("/v1/personas")).json()["active_persona_id"] == base
    return committed.json()


async def _trial(client, batch, question, plot=False):
    target = (await client.get(ROOT + "/model?purpose=trial")).json()
    return await client.post(f"{ROOT}/{batch['id']}/trial", json={
        "model_ref": target["model_ref"], "revision": batch["revision"], "message": question,
        **({"mode": "plot"} if plot else {}),
    })


async def _activate(client, archive):
    res = await client.post(f"/v1/personas/{archive['persona_id']}/activate")
    assert res.status_code == 200, res.text


async def _operational_counts():
    async with session_scope() as s:
        return [await s.scalar(select(func.count()).select_from(model))
                for model in (AgendaPlanRow, CommitmentRow, ScheduleIntentionRow, Turn)]


async def test_worldbook_owner_trial_trigger_pov_worldline_and_revoke(logged_in, monkeypatch):
    client = logged_in.client
    seen = await _model(logged_in, monkeypatch)
    before = await _operational_counts()
    a, b = await _archive(client), await _archive(client, RIVAL)
    assert a["persona_id"] != b["persona_id"]
    for archive, value, rival in [(a, KNOWN, RIVAL), (b, RIVAL, KNOWN)]:
        search = await client.get(f"{ROOT}/{archive['id']}/shelves/worldbook", params={"query": KEY})
        assert search.status_code == 200 and search.json()["worldline"] == archive["id"]
        assert (await _trial(client, archive, f"那扇{KEY}什么样？")).status_code == 200
        prompt = str(seen[-1])
        assert value in prompt and all(x not in prompt for x in [rival, HIDDEN, PLOT, RAW])
        assert (await _trial(client, archive, "今天吃了什么？")).status_code == 200
        assert value not in str(seen[-1])
    assert (await _trial(client, a, "试演拟议版本", plot=True)).status_code == 200
    assert PLOT in str(seen[-1]) and KNOWN not in str(seen[-1]) and "假设" in seen[-1][2]
    result = await client.post(f"{ROOT}/{a['id']}/withdraw-shelf", json={
        "revision": a["revision"], "shelf": "worldbook",
    })
    assert result.status_code == 200, result.text
    assert (await _trial(client, a, KEY)).status_code == 409
    assert (await _trial(client, result.json(), KEY)).status_code == 200
    assert KNOWN not in str(seen[-1])
    assert (await _trial(client, b, KEY)).status_code == 200
    assert RIVAL in str(seen[-1])
    assert await _operational_counts() == before


async def test_worldbook_disclosure_trigger_is_explicit_and_normal_web_stays_closed(logged_in, monkeypatch):
    client = logged_in.client
    seen = await _model(logged_in, monkeypatch)
    a = await _archive(client)
    await _activate(client, a)
    chat = await client.post("/v1/sessions", json={"title": str(uuid4())})
    assert chat.status_code in (200, 201), chat.text
    sid = chat.json()["session_id"]
    # The app currently creates windows with startup persona_id. Pin explicitly
    # here so this fixture tests worldbook handoff, not the default persona bug.
    async with session_scope() as s:
        w = await s.get(Window, sid)
        w.persona_id = a["persona_id"]
        other = await IdentityService(s).create_user(
            username="worldbook-audit-visitor", password="synthetic-visitor-password",
        )
        (await s.get(Subject, other.subject_id)).display_name = "Kokona"  # same display name is not identity
        await s.flush()
        for wid, subject, visibility in [
            ("worldbook-other", other.subject_id, "subject_private"),
            ("worldbook-group", logged_in.subject_id, "group_scope"),
        ]:
            s.add(Window(id=wid, subject_id=subject, actor_id=w.actor_id,
                         persona_id=w.persona_id, visibility=visibility, channel="web"))
    target = (await client.get("/v1/disclosure/model")).json()

    async def preview(question):
        result = await client.post(f"/v1/disclosure/{sid}/trial", json={
            "approved_target": target, "message": question,
        })
        assert result.status_code == 200 and result.json()["reply"] == "（沉默）"
        return str(seen[-1])

    async with AsyncClient(transport=ASGITransport(app=logged_in.app),
                           base_url=str(client.base_url), headers=client.headers) as visitor:
        login = await visitor.post("/v1/auth/login", json={
            "username": "worldbook-audit-visitor", "password": "synthetic-visitor-password",
        })
        assert login.status_code == 200, login.text
        cross = await visitor.get(f"{ROOT}/{a['id']}/shelves/worldbook")
        assert cross.status_code == 403 and KNOWN not in cross.text
        blocked = await visitor.post(f"/v1/disclosure/{sid}/trial", json={
            "approved_target": target, "message": KEY,
        })
        assert blocked.status_code == 403 and KNOWN not in blocked.text

    trigger = f"你知道{KEY}吗？"
    assert KNOWN not in await preview(trigger)  # even real keywords require a source grant
    wanted, author_only, plot = a["draft"]["claims"][:3]

    def ref(claim):
        return f"role-inheritance:{a['id']}:{claim['id']}"

    for wid, claim in [(sid, author_only), (sid, plot), ("worldbook-other", wanted),
                       ("worldbook-group", wanted)]:
        grant = await _set(logged_in, wid, ref(claim), a["revision"], "detail")
        assert grant.status_code == 409, grant.text
    grant = await _set(logged_in, sid, ref(wanted), a["revision"], "detail")
    assert grant.status_code == 200, grant.text
    text = await preview(trigger)
    assert KNOWN in text and all(x not in text for x in [HIDDEN, PLOT, RAW])
    assert KNOWN not in await preview("今天吃了什么？")
    async with session_scope() as s:
        await AwarenessService(s).set_mode(logged_in.subject_id, IsolationMode.sealed)
    assert KNOWN not in await preview(trigger)
    async with session_scope() as s:
        await AwarenessService(s).set_mode(logged_in.subject_id, IsolationMode.per_window)
    # Readopted scopes require fresh grants, not reuse of a permission from before sealing.
    assert KNOWN not in await preview(trigger)
    seen.clear()
    await _send(client, sid, trigger)
    live = [x for x in seen if isinstance(x[1], str) and KEY in x[1]]
    assert live and KNOWN not in str(live), "explicit trial grant must not widen normal chat"
    revoked = await client.post(f"{ROOT}/{a['id']}/withdraw-shelf", json={
        "revision": a["revision"], "shelf": "worldbook",
    })
    assert revoked.status_code == 200, revoked.text
    assert KNOWN not in await preview(trigger)


@pytest.mark.usefixtures("enabled_group_replies")
async def test_current_onebot_private_and_group_model_boundaries(logged_in, monkeypatch):
    client = logged_in.client
    seen = await _model(logged_in, monkeypatch)
    await _activate(client, await _archive(client))
    fake = FakeOneBot()
    _install(logged_in, fake)
    await _bind(logged_in)
    for fields, expected in [
        (dict(message_id=17076, message=f"{KEY}怎么进？"), "send_private_msg"),
        (dict(message_id=17077, message=f"[CQ:at,qq=10001]{KEY}怎么进？",
              group_id=int(GROUP), message_type="group", sub_type="normal"), "send_group_msg"),
    ]:
        seen.clear()
        result = await _post(logged_in, _event_body(**fields))
        assert result.status_code == 200, result.text
        await _prompt_for(result.json())
        assert any(c["action"] == expected for c in fake.sent)
        live = [x for x in seen if isinstance(x[1], str) and KEY in x[1]]
        assert live, seen
        assert all(secret not in str(live) for secret in (KNOWN, HIDDEN, PLOT, RAW)), expected
