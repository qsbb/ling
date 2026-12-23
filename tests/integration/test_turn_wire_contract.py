"""The Web and mobile examples must also be replies from the real v1 routers."""

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from ling.contracts.turns import StopReceipt, TurnFinished, TurnResumed
from ling.contracts.v1 import ErrorResponse, Origin
from ling.domains.conversation.service import ConversationService
from ling.infra.db import session_scope
from ling.infra.models import Turn
from ling.kernel.turn import ActorSequencer
from tests.integration.conftest import TestEnv, read_sse
from tests.integration.test_logs_api import _login_as_member
from tests.regression.chat_fixture import new_window

SAMPLES = json.loads((Path(__file__).parents[1] / "fixtures/turn_receipts.json").read_text())
URL = "/v1/turns/t"


async def _seed(env: TestEnv, state: str) -> str:
    window = await new_window(env)
    async with session_scope() as session:
        session.add(Turn(id="t", window_id=window, client_turn_id="once", state=state, attempt=2))
    return window


async def _resume(env: TestEnv, case: str) -> None:
    response = await env.client.get(f"{URL}/resume?attempt=2")
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/event-stream")
    events = [{"event": name, "data": data} for name, data in await read_sse(response)]
    assert events == SAMPLES["resume"][case]


async def test_model_auth_failure_is_safe_live_and_after_disconnect(logged_in: TestEnv) -> None:
    from ling.api.routes.chat import _sse

    raw = "sensitive upstream response"
    wire = _sse("turn.failed", {
        "turn_id": "t", "state": "failed",
        "error": {"code": "unauthorized", "message": raw, "detail": raw, "retriable": False},
    }).decode()
    assert raw not in wire and "模型服务拒绝认证" in wire and "重新登录" not in wire
    assert json.loads(wire.split("data: ", 1)[1])["error"]["retriable"] is False
    await _seed(logged_in, "failed")
    async with session_scope() as session:
        turn = await session.get(Turn, "t")
        turn.error_code, turn.error_detail = "unauthorized", raw
    response = await logged_in.client.get(f"{URL}/resume?attempt=2")
    assert raw not in response.text
    event, body = (await read_sse(response))[-1]
    assert event == "turn.finished"
    assert body["error"]["code"] == "unauthorized" and "模型服务拒绝认证" in body["error"]["message"]
    assert body["error"]["retriable"] == body["retriable"]
    await _login_as_member(logged_in)
    denied = await logged_in.client.get(f"{URL}/resume?attempt=2")
    assert denied.status_code == 404 and "模型服务" not in denied.text


async def test_stop_keeps_pending_and_terminal_receipts_separate(logged_in: TestEnv) -> None:
    await _seed(logged_in, "streaming")
    client = logged_in.client
    for method, action in ((client.get, "resume"), (client.post, "stop")):
        stale = await method(f"{URL}/{action}?attempt=1")
        assert stale.status_code == 409
        assert ErrorResponse.model_validate(stale.json()).error.code == "conflict"
    async with session_scope() as session:
        turn = await session.get(Turn, "t")
        assert turn and turn.state == "streaming" and turn.attempt == 2
    for case in ("stopping", "stopped"):
        stopped = await client.post(f"{URL}/stop?attempt=2")
        assert stopped.status_code == 200 and stopped.json() == SAMPLES["stop"][case]
        await _resume(logged_in, case)


@pytest.mark.parametrize("case", ["failed", "snapshot", "deferred"])
async def test_saved_result_survives_stop_and_is_scoped_to_its_owner(logged_in: TestEnv, case: str) -> None:
    state = "failed" if case == "failed" else "completed"
    window = await _seed(logged_in, state)
    async with session_scope() as session:
        if case == "snapshot":
            await ConversationService(session).add_message(
                window, role="actor", text="完整答复", turn_id="t", attempt=2,
            )
        elif case == "deferred":
            writer = ActorSequencer(
                session, actor_id=logged_in.settings.actor_id, persona_id=logged_in.settings.persona_id,
            )
            await writer.commit_event(
                type="turn.completed", origin=Origin.model_inference, subject_id=logged_in.subject_id,
                window_id=window, causation_id="t",
                payload={"attempt": 2, "deferred": {"turn_id": "t", "applied_seconds": 30}},
            )
    client = logged_in.client
    stopped = await client.post(f"{URL}/stop")
    assert stopped.status_code == 200 and stopped.json() == SAMPLES["stop"][state]
    await _resume(logged_in, case)
    await _login_as_member(logged_in)
    for response in (await client.get(f"{URL}/resume"), await client.post(f"{URL}/stop")):
        assert response.status_code == 404 and "完整答复" not in response.text


async def test_openapi_describes_wire_data_and_not_a_json_stream(web_env: TestEnv) -> None:
    spec = web_env.app.openapi()
    paths = spec["paths"]
    turn = "/v1/turns/{turn_id}"
    stop = paths[f"{turn}/stop"]["post"]["responses"]
    replay = paths[f"{turn}/resume"]["get"]["responses"]
    for responses in (stop, replay):
        for code in ("401", "404", "409"):
            schema = responses[code]["content"]["application/json"]["schema"]
            assert schema["$ref"].endswith("/ErrorResponse")
    receipt = stop["200"]["content"]["application/json"]["schema"]
    assert set(spec["components"]["schemas"][receipt["$ref"].split("/")[-1]]["required"]) == {
        "turn_id", "state", "attempt", "was_running",
    }
    assert set(replay["200"]["content"]) == {"text/event-stream"}
    stream = replay["200"]["content"]["text/event-stream"]
    assert stream["schema"]["type"] == "string"
    assert all(key in {"schema", "example", "examples", "encoding"} or key.startswith("x-") for key in stream)
    events = stream["x-itemSchema"]["oneOf"]
    fields = {
        entry["properties"]["event"]["const"]: entry["properties"]["data"]["contentSchema"]
        for entry in events
    }
    assert set(fields) == {"turn.resumed", "turn.snapshot", "delta", "turn.deferred", "turn.finished"}
    assert all({"turn_id", "attempt"} <= set(model["required"]) for model in fields.values())
    assert {"from", "complete", "state", "retriable"} <= set(fields["turn.resumed"]["required"])
    assert {"text", "reason"} <= set(fields["turn.snapshot"]["required"])
    assert set(fields["turn.finished"]["properties"]["state"]["enum"]) == {"failed", "completed", "stopped"}


def test_strict_integer_and_terminal_boundaries() -> None:
    for key in ("invalid", "missing"):
        with pytest.raises(ValidationError):
            StopReceipt.model_validate(SAMPLES["stop"][key])
    for bad in ({"state": "stopping"}, {"attempt": True}, {"retriable": "false"}):
        with pytest.raises(ValidationError):
            TurnFinished.model_validate({**SAMPLES["resume"]["failed"][-1]["data"], **bad})
    with pytest.raises(ValidationError):
        TurnResumed.model_validate({**SAMPLES["resume"]["stopping"][0]["data"], "from": -1})
