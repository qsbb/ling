"""P1A + P1B + P2: real producer routes/PG, a recording model, no external messages."""
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration.test_chat_disclosure import _setup

pytestmark = pytest.mark.w0_web


async def test_reviewed_past_and_real_calendar_go_through_one_audience_gate(logged_in, monkeypatch):
    env, root = logged_in, "/v1/role-inheritance"
    client = env.client
    await _setup(env)
    raw, past, title = "原作草稿中的台词", "为老朋友留一把雨伞", "青桐商场团建"
    batch = None
    revoke_in_flight = False
    captured = []

    async def generate(config, *, profile, messages, allow_fallback, tools):
        assert not allow_fallback and not tools
        if profile == "memory.extract":
            ref = json.loads(messages[-1].content)["spans"][0]["span_id"]
            evidence = [{"span_id": ref, "quote": raw}]
            answer = json.dumps({
                "people": [{"id": "p", "label": "甲", "role": "focus", "evidence": evidence}],
                "claims": [{"kind": "value", "text": past, "people": ["p"], "awareness": "witnessed",
                            "strength": "inferred", "evidence": evidence}],
            }, ensure_ascii=False)
        else:
            captured.append([m.content for m in messages])
            answer = "（沉默）"
            if revoke_in_flight:
                revoked = await client.post(root + "/" + batch["id"] + "/revoke",
                                            json={"revision": batch["revision"]})
                assert revoked.status_code == 200
                answer = past
        yield ModelChunk(delta=answer), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=answer)

    monkeypatch.setattr(env.app.state.router, "stream", generate)
    base = await client.post("/v1/personas", json={"display_name": "基准", "system_prompt": "平常心"})
    assert base.status_code == 201
    model = (await client.get(root + "/model")).json()
    analysis = await client.post(root + "/analyze", json={
        "source_kind": "novel", "source_text": raw + "：甲把最后一把伞留下。",
        "base_persona_id": base.json()["persona_id"], "focus": "甲", "display_name": "小甲",
        "model_ref": model["model_ref"], "allow_model_transfer": True,
    })
    assert analysis.status_code == 200, analysis.text
    pending = analysis.json()
    claim = pending["draft"]["claims"][0]["id"]
    path = root + "/" + pending["id"]
    review = await client.patch(path, json={
        "revision": pending["revision"], "display_name": "小甲", "people": [],
        "claims": [{"id": claim, "text": past, "accepted": True}],
    })
    assert review.status_code == 200, review.text
    verified = review.json()
    commit = await client.post(path + "/commit", json={
        "revision": verified["revision"], "review_ref": verified["review_ref"],
    })
    assert commit.status_code == 200, commit.text
    batch = commit.json()
    candidate = {"preview_persona_id": batch["persona_id"]}
    role = f"role-inheritance:{batch['id']}:{claim}"
    tomorrow = (datetime.now(UTC) + timedelta(days=3)).date()
    settings = dict(title=title, date_start=str(tomorrow), date_end=str(tomorrow))
    appt = await client.post("/v1/life/calendar", json={
        **settings, "request_key": str(uuid4()), "kind": "appointment", "start_minute": 840,
        "end_minute": 900,
    })
    assert appt.status_code == 200, appt.text
    intent = await client.post("/v1/life/calendar", json={
        **settings, "request_key": str(uuid4()), "title": "想去书店", "kind": "intent",
        "duration_minutes": 45,
    })
    assert intent.status_code == 200, intent.text
    monthly = await client.get("/v1/life/calendar", params={"month": tomorrow.strftime("%Y-%m")})
    assert monthly.status_code == 200
    ids = {entry["id"]: entry["revision"] for entry in monthly.json()["entries"]}
    appointment_ref, intention_ref = ("agenda_plan:" + appt.json()["id"],
                                      "schedule_intention:" + intent.json()["id"])

    async def grant(window, ref, revision, level, persona=None):
        return await client.put(f"/v1/disclosure/{window}/grant", json={
            **(persona or {}), "source_ref": ref, "source_revision": revision,
            "expected_revision": 0, "level": level,
            "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        })

    assert (await grant("a", role, batch["revision"], "detail")).status_code == 409  # wrong canon
    assert (await grant("b", role, batch["revision"], "detail", candidate)).status_code == 409
    for ref, revision in ((role, batch["revision"]), (appointment_ref, ids[appt.json()["id"]]),
                          (intention_ref, ids[intent.json()["id"]])):
        assert (await grant("a", ref, revision, "detail", candidate)).status_code == 200
    assert (await grant("b", appointment_ref, ids[appt.json()["id"]], "busy")).status_code == 200
    assert (await grant("b", intention_ref, ids[intent.json()["id"]], "busy")).status_code == 409
    assert (await grant("g", appointment_ref, ids[appt.json()["id"]], "detail")).status_code == 409

    target = (await client.get("/v1/disclosure/model")).json()
    body = {"message": "后天你想做什么？", "approved_target": target}
    for w, identity in (("a", candidate), ("b", {})):
        reply = await client.post(f"/v1/disclosure/{w}/trial", json={**body, **identity})
        assert reply.status_code == 200, reply.text
        assert reply.json()["reply"] == "（沉默）"  # permission did not force disclosure
    a, b = ("".join(msg) for msg in captured)
    assert past in a and title in a and "想去书店" in a and raw not in a
    assert "有安排" in b and all(term not in b for term in (past, title, raw, "想去书店"))
    revoke_in_flight = True
    stale = await client.post("/v1/disclosure/a/trial", json={**body, **candidate})
    assert stale.status_code == 409 and past not in stale.text
    after = await client.post("/v1/disclosure/a/trial", json={**body, **candidate})
    assert after.status_code == 409 and len(captured) == 3
