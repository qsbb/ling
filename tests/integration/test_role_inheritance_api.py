import asyncio
import json

from sqlalchemy import func, select

from ling.api.routes import role_inheritance
from ling.domains.role_inheritance.service import load_committed_owner_material
from ling.infra.db import session_scope
from ling.infra.models import Persona, Subject, Turn
from ling.infra.role_inheritance import RoleInheritanceBatch
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk

ROOT = "/v1/role-inheritance"


async def test_review_commit_is_private_idempotent_and_trial_never_writes_turn(logged_in, monkeypatch):
    client = logged_in.client
    sent = []

    async def fake_model(config, *, profile, messages, allow_fallback, tools):
        assert not allow_fallback and not tools
        assert [message.role for message in messages] == ["system", "user"]
        sent.append((profile, messages))
        user = json.loads(messages[-1].content)
        if profile == "dialogue.fast":
            assert "source_kind" in user
            assert "旁白秘密" not in messages[-1].content
            assert "私有原文" not in messages[-1].content
            assert "按计划等半小时" in messages[-1].content
            content = "我先等你半小时，到了说一声。"
        else:
            span, mystery = user["spans"]
            person = str(user["focus"])
            content = json.dumps({
                "people": [{
                    "id": "focus", "label": person, "role": "focus",
                    "evidence": [{"span_id": span["span_id"], "quote": "私有原文"}],
                }],
                "claims": [
                    {
                        "kind": "value", "text": f"{person}好像愿意等",
                        "people": ["focus"], "awareness": "witnessed", "strength": "inferred",
                        "evidence": [{"span_id": span["span_id"], "quote": "私有原文"}],
                    }, {
                        "kind": "world", "text": "旁白秘密不能视为角色知情",
                        "people": [], "awareness": "narrator_only", "strength": "explicit",
                        "evidence": [{"span_id": mystery["span_id"], "quote": "旁白秘密"}],
                    },
                ],
            }, ensure_ascii=False)
        yield ModelChunk(delta=content), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=content)

    monkeypatch.setattr(logged_in.app.state.router, "stream", fake_model)
    original_model = role_inheritance._model

    def with_transfer(config, purpose):
        info, profile = original_model(config, purpose)
        return info.model_copy(update={"transfer_requires_confirmation": True}), profile

    # Exercise the external-model approval gate without contacting a provider.
    monkeypatch.setattr(role_inheritance, "_model", with_transfer)
    active = (await client.get("/v1/personas")).json()["active_persona_id"]
    base = await client.post("/v1/personas", json={
        "display_name": "基准人格", "system_prompt": "在意朋友的准时与回应", "typing_chars_per_second": 3.5,
    })
    assert base.status_code == 201, base.text
    model = await client.get(ROOT + "/model")
    assert model.status_code == 200, model.text
    data = {
        "source_kind": "novel", "source_text": "私有原文：甲等乙。\n旁白秘密：过了午夜。",
        "base_persona_id": base.json()["persona_id"], "focus": "甲", "display_name": "档案角色",
        "model_ref": model.json()["model_ref"], "allow_model_transfer": True,
    }

    stale_model = await client.post(ROOT + "/analyze", json={**data, "model_ref": "0" * 64})
    assert stale_model.status_code == 409 and not sent
    denied = await client.post(ROOT + "/analyze", json=data, headers={"Origin": "https://else.invalid"})
    assert denied.status_code == 403 and not sent
    no_consent = await client.post(ROOT + "/analyze", json={**data, "allow_model_transfer": False})
    assert no_consent.status_code == 403 and not sent
    assert no_consent.json()["error"]["detail"] == "model_consent_required"
    response = await client.post(ROOT + "/analyze", json=data)
    assert response.status_code == 200, response.text
    first = response.json()
    assert first["persona_id"] is None and first["state"] == "review_ready"
    with_another_focus = await client.post(ROOT + "/analyze", json={
        **data, "focus": "乙", "remap_job_id": first["id"], "expected_revision": 1,
    })
    assert with_another_focus.status_code == 200, with_another_focus.text
    batch = with_another_focus.json()
    assert batch["id"] == first["id"] and batch["revision"] == 2
    assert batch["draft"]["people"][0]["label"] == "乙" and len(sent) == 2
    path = ROOT + "/" + batch["id"]
    stale = await client.post(path + "/commit", json={
        "revision": first["revision"], "review_ref": first["review_ref"],
    })
    assert stale.status_code == 409
    unapproved = await client.post(path + "/commit", json={
        "revision": batch["revision"], "review_ref": batch["review_ref"],
    })
    assert unapproved.status_code == 422
    reviewed = await client.patch(path, json={
        "revision": batch["revision"], "display_name": batch["display_name"], "people": [],
        "claims": [
            {"id": batch["draft"]["claims"][0]["id"], "text": "按计划等半小时", "accepted": True},
            {"id": batch["draft"]["claims"][1]["id"], "text": "旁白秘密", "accepted": True},
        ],
    })
    assert reviewed.status_code == 200, reviewed.text
    final = reviewed.json()
    again = await client.post(path + "/commit", json={
        "revision": batch["revision"], "review_ref": batch["review_ref"],
    })
    assert again.status_code == 409
    payload = {"revision": final["revision"], "review_ref": final["review_ref"]}
    before = (await client.get("/v1/personas")).json()["total"]
    pair = await asyncio.gather(*[client.post(path + "/commit", json=payload) for _ in range(2)])
    assert all(item.status_code == 200 for item in pair), [item.text for item in pair]
    saved = pair[0].json()
    assert saved["persona_id"] and saved["persona_id"] == pair[1].json()["persona_id"]
    personas = (await client.get("/v1/personas")).json()
    assert personas["active_persona_id"] == active and personas["total"] == before + 1
    trial_info = (await client.get(ROOT + "/model?purpose=trial")).json()
    trial_input = {
        "revision": saved["revision"], "model_ref": trial_info["model_ref"],
        "allow_model_transfer": True, "message": "小伙伴迟到了，怎么办？",
    }
    async with session_scope() as session:
        count = await session.scalar(select(func.count()).select_from(Turn))
    no_trial_consent = await client.post(path + "/trial", json={**trial_input, "allow_model_transfer": False})
    assert no_trial_consent.status_code == 403 and len(sent) == 2
    trial = await client.post(path + "/trial", json=trial_input)
    assert trial.status_code == 200, trial.text
    assert "我先等你半小时" in trial.json()["reply"]
    async with session_scope() as session:
        assert await session.scalar(select(func.count()).select_from(Turn)) == count
        person = await session.get(Persona, saved["persona_id"])
        assert person.typing_chars_per_second == 3.5
        assert "按计划等半小时" not in str(person.traits)
        owner = await session.get(Subject, logged_in.subject_id)
        args = dict(
            actor_id=logged_in.settings.actor_id, persona_id=saved["persona_id"],
            viewer_subject_id=owner.id, forget_generation=owner.forget_generation,
            is_group=False, sealed=False,
        )
        material = await load_committed_owner_material(session, **args)
        assert [item["text"] for item in material] == ["按计划等半小时"]
        assert material[0]["source_ref"].startswith("role-inheritance:" + saved["id"])
        assert not await load_committed_owner_material(session, **{**args, "is_group": True})
        assert not await load_committed_owner_material(session, **{**args, "sealed": True})
        assert not await load_committed_owner_material(session, **{**args, "viewer_subject_id": "other"})
        assert not await load_committed_owner_material(session, **{**args, "forget_generation": 99})
    revoked = await client.post(path + "/revoke", json={"revision": saved["revision"]})
    assert revoked.status_code == 200 and revoked.json()["draft"] is None
    assert (await client.post(path + "/trial", json=trial_input)).status_code == 409
    assert len(sent) == 3
    async with session_scope() as session:
        assert not await load_committed_owner_material(session, **args)
        assert (await session.get(RoleInheritanceBatch, saved["id"])).draft == {}
