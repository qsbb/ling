"""Witness the agreement in a private turn, then exercise the actual worker and delivery queue."""

import json
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import WorkRow, utcnow
from ling.kernel.work import delivery
from tests.integration import test_tools_turn_wiring as wiring
from tests.integration.test_tools_turn_wiring import endpoint as endpoint
from tests.integration.test_work import Model, advance, command, get, post
from tests.integration.test_work_branches import decide
from tests.integration.test_work_terms import submit


async def open_window(e):
    return (await e.client.post("/v1/sessions", json={"title": "写游记"})).json()["session_id"]


def call(index, action, **args):
    return (
        {
            "tool_calls": [
                {
                    "index": 0,
                    "id": f"call_{index}",
                    "type": "function",
                    "function": {
                        "name": "work_manage",
                        "arguments": json.dumps(dict(action=action, **args), ensure_ascii=False),
                    },
                }
            ]
        },
        "tool_calls",
    )


async def turn(e, endpoint, win, text, *actions):
    endpoint.requests.clear()
    endpoint.tool_name = "work_manage"
    endpoint.script = [*actions, ({"content": "已核对。"}, "stop")]
    response = await e.client.post(
        f"/v1/sessions/{win}/turns", json={"client_turn_id": "chat-terms", "text": text}
    )
    assert response.status_code == 200
    assert wiring._reply_text(await wiring.read_sse(response)) == "已核对。"
    assert len(endpoint.requests) == len(actions) + 1
    return [
        json.loads(msg["content"])
        for msg in endpoint.requests[-1]["messages"]
        if msg["role"] == "tool"
    ]


def spec(endpoint):
    return next(
        x["function"]
        for x in endpoint.requests[0]["tools"]
        if x["function"]["name"] == "work_manage"
    )


@pytest.mark.parametrize("platform", [False, True])
async def test_chat_distinguishes_start_deadline_recurrence_and_delivery(
    logged_in, endpoint, platform
):
    e = logged_in
    await wiring._bind_model(e, enabled=True, kind="local")
    now = utcnow()
    t = now + timedelta(hours=4)
    end = now + timedelta(days=4)
    text = "从今晚开始，每天写一篇小记并交稿，到周末为止。错过的那天不用追补。"
    endpoint.tool_name = "work_manage"
    endpoint.arguments = dict(
        action="start",
        due=t.isoformat(),
        deadline=end.isoformat(),
        interval_days=1,
        missed="skip",
        delivery="deliver",
    )
    if platform:
        connector = wiring.FakeOneBot()
        wiring._install(e, connector)
        await wiring._bind(e)
        r = await wiring._post(e, wiring._event_body(message=text, raw_message=text))
        assert r.status_code == 200
    else:
        await wiring._web_turn(e, text=text)
    fields = spec(endpoint)["parameters"]["properties"]
    assert set(fields) >= {"deadline", "due", "missed", "interval_days"}
    async with session_scope() as db:
        w = (await db.scalars(select(WorkRow))).one()
    assert (
        w.wake_at == t
        and w.deadline == end
        and w.source["interval"] == 1
        and w.source["missed"] == "skip"
    )
    assert not w.source["series_delivery"] and w.delivery == {
        "mode": "deliver",
        "state": "permission",
    }
    assert not await advance(e.settings, Model(), clock=lambda: now)
    model = Model(dict(action="write", text="街边买花。"))
    assert await advance(e.settings, model, clock=lambda: t)
    assert datetime.fromisoformat(model.inputs[0]["截止"]) == end
    ref = (await get(e, w.id))["latest"]
    assert await advance(
        e.settings, Model(dict(action="submit", ref=ref, note="已核对")), clock=lambda: t
    )
    assert (await get(e, w.id))["state"] == "permission"
    assert not await delivery.dispatch(e.settings, clock=lambda: t)


@pytest.mark.parametrize(
    "case",
    ["due_only", "deadline_only", "inverted", "start_missing", "zone_missing", "invalid_missed"],
)
async def test_bad_chat_time_never_silently_becomes_an_immediate_task(logged_in, endpoint, case):
    e = logged_in
    await wiring._bind_model(e, enabled=True, kind="local")
    t = utcnow() + timedelta(hours=4)
    params = {
        "due_only": dict(due=t.isoformat()),
        "deadline_only": dict(deadline=t.isoformat()),
        "inverted": dict(due=t.isoformat(), deadline=(t - timedelta(hours=1)).isoformat()),
        "start_missing": dict(interval_days=2),
        "zone_missing": dict(deadline=t.replace(tzinfo=None).isoformat()),
        "invalid_missed": dict(missed="skip"),
    }[case]
    endpoint.tool_name = "work_manage"
    endpoint.arguments = dict(action="start", **params)
    await wiring._web_turn(e, text="请记下这个约定。")
    rows = (await e.client.get("/v1/work")).json()
    if case in {"due_only", "deadline_only"}:
        assert len(rows) == 1
        result = json.loads(
            json.loads(
                [x for x in endpoint.requests[-1]["messages"] if x["role"] == "tool"][-1]["content"]
            )["data"]
        )
        assert datetime.fromisoformat(result["wake_at" if case == "due_only" else "deadline"]) == t
        assert (result["deadline"] is None) == (case == "due_only")
        assert datetime.fromisoformat(result["wake_at"]) <= t
    else:
        assert not rows


@pytest.mark.parametrize("mode", ["start", "revise", "mismatch", "term_change", "missed"])
async def test_chat_replanning_preserves_time_semantics_without_granting_send(
    logged_in, endpoint, mode
):
    e = logged_in
    await wiring._bind_model(e, enabled=True, kind="local")
    win = await open_window(e)
    before = utcnow() + timedelta(hours=8)
    new = before - timedelta(hours=2)
    wid = (
        await post(
            e,
            dict(
                objective="写一则山间游记",
                window_id=win,
                delivery="deliver",
                deadline=before.isoformat(),
            ),
        )
    )["id"]
    await decide(e, "write", text="早晨的山路")
    old = await get(e, wid)
    text = "原稿改为晚上的山路，按新时间交稿"
    args = {
        "start": dict(action="reschedule", due=new.isoformat()),
        "revise": dict(action="revise", deadline=new.isoformat()),
        "mismatch": dict(action="reschedule", deadline=new.isoformat()),
        "term_change": dict(action="revise", delivery="none"),
        "missed": dict(action="pause", missed="skip"),
    }[mode]
    (result,) = await turn(e, endpoint, win, text, call(0, id=wid, **args))
    fresh = await get(e, wid)
    if mode in {"mismatch", "term_change", "missed"}:
        assert old["version"] == fresh["version"] and fresh["state"] == old["state"]
        return
    actual = json.loads(result["data"])
    assert actual["delivery_mode"] == "deliver"
    if mode == "start":
        assert fresh["latest"] == old["latest"]
        assert (
            datetime.fromisoformat(actual["wake_at"]) == new
            and datetime.fromisoformat(actual["deadline"]) == before
        )
        assert not await advance(e.settings, Model())
        return
    assert fresh["revision"] == 2 and fresh["latest"] is None
    assert (
        datetime.fromisoformat(actual["deadline"]) == new
        and datetime.fromisoformat(actual["wake_at"]) < new
    )
    assert fresh["delivery"]["state"] == actual["delivery"] == "permission"
    view = await decide(e, "write", text="晚上的山路")
    assert view["要求"] == text and "早晨的山路" not in str(view)
    await submit(e, wid)
    assert not await delivery.dispatch(e.settings)
    await command(e, wid, "allow_delivery", text="deliver")
    assert await delivery.dispatch(e.settings)
    assert (await get(e, wid))["delivery"]["state"] == "delivered"
