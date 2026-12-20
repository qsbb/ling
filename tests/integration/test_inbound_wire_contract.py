"""Verify the operator projection with actual v1 responses, including legacy evidence."""

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from ling import inbound_diagnostics as diag
from ling.contracts.inbound import InboundPhase
from ling.infra.db import session_scope
from ling.infra.models import (
    DeliveryReceiptRow,
    IdempotencyKey,
    InboundDiagnostic,
    OneBotRecoveryReceiver,
    Operation,
    utcnow,
)
from ling.infra.security import new_id
from tests.integration.conftest import TestEnv
from tests.integration.test_logs_api import _login_as_member

PHASES = json.loads((Path(__file__).parents[1] / "fixtures/turn_receipts.json").read_text())["phases"]
URL = "/v1/logs/inbound"


async def test_inbound_contract_preserves_missing_zero_and_owner_fields(logged_in: TestEnv) -> None:
    client = logged_in.client
    for case, facts in PHASES.items():
        await diag.publish_inbound(
            scope="sample", event_id=case, channel="onebot", is_group=False,
            text="不得回传正文", **facts,
        )
    response = await client.get(URL)
    assert response.status_code == 200 and "不得回传正文" not in response.text
    assert set(response.json()) == {"items", "capacity", "history_limit"}
    items = {entry["id"]: entry["current"] for entry in response.json()["items"]}
    assert len(items) == len(PHASES)
    for case, facts in PHASES.items():
        current = items[diag.event_diagnostic_id("sample", case)]
        if case in {"overflow", "invalid", "empty", "conflict"}:
            assert current["status"] == "delivery_unknown" and current["reason"] == "delivery_uncertain"
            if case == "conflict":
                assert (current["parts_sent"], current["parts_total"]) == (1, 2)
            else:
                assert "parts_sent" not in current and "parts_total" not in current
        else:
            assert {k: v for k, v in current.items() if k not in {"at", "reason_label"}} == facts
    async with session_scope() as session:
        session.add(OneBotRecoveryReceiver(
            actor_id=logged_in.settings.actor_id, instance_id="east", epoch=1,
            owner_subject_id=logged_in.subject_id, account_digest="0" * 64, updated_at=utcnow(),
        ))
    owner = (await client.get(URL, params={"onebot": "east"})).json()
    assert owner["onebot"] == "east" and owner["intake"]["revision"] == 0
    assert "last_group_frame_at" in owner and owner["last_group_frame_at"] is None
    await _login_as_member(logged_in)
    for params in ({}, {"onebot": "east"}):
        denied = await client.get(URL, params=params)
        assert denied.status_code == 403 and "items" not in denied.json()


async def test_legacy_history_and_duplicate_receipts_cannot_turn_failure_into_success(logged_in: TestEnv) -> None:
    turn = new_id("turn")
    now = utcnow()
    async with session_scope() as session:
        session.add(InboundDiagnostic(
            id=diag.event_diagnostic_id("sample", "part"), channel="onebot", is_group=None,
            updated_at=now, phases=[
                {**PHASES["invalid"], "at": now.isoformat(), "detail": "不可公开的旧正文"},
                {**PHASES["failed"], "at": now.isoformat(), "turn_id": turn, "parts_sent": 0},
            ],
        ))
        for part, outcome in ((1, "succeeded"), (2, "failed")):
            operation = new_id("op")
            session.add(Operation(id=operation, actor_id=logged_in.settings.actor_id, kind="delivery", state=outcome))
            session.add(IdempotencyKey(
                id=new_id("idem"), scope="delivery_part", key=f"plan_{turn}:{part}", result_ref=operation,
            ))
            for state in (["sent", "delivered", "failed"] if part == 1 else ["failed"]):
                session.add(DeliveryReceiptRow(
                    id=new_id("rcpt"), operation_id=operation, channel="onebot",
                    state=state, detail="不可公开的回执内容",
                ))
    response = await logged_in.client.get(URL)
    assert response.status_code == 200 and "不可公开" not in response.text
    (entry,) = response.json()["items"]
    current = entry["current"]
    assert (current["status"], current["parts_sent"], current["parts_total"]) == ("send_failed", 1, 2)
    old, original = entry["history"]
    assert old["status"] == "delivery_unknown" and "parts_sent" not in old
    assert original["parts_sent"] == 0 and original["status"] == "send_failed"


async def test_openapi_inbound_phase_is_typed_at_both_positions(web_env: TestEnv) -> None:
    doc = web_env.app.openapi()
    response = doc["paths"][URL]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    schemas = doc["components"]["schemas"]
    view = schemas[response["$ref"].split("/")[-1]]["properties"]
    entry = schemas[view["items"]["items"]["$ref"].split("/")[-1]]["properties"]
    assert entry["current"] == entry["history"]["items"]
    phase = schemas[entry["current"]["$ref"].split("/")[-1]]
    assert {"parts_total", "parts_sent"} <= set(phase["properties"]) - set(phase["required"])
    assert {"delivery_unknown", "send_failed", "delivered"} <= set(phase["properties"]["status"]["enum"])


@pytest.mark.parametrize("case", ["overflow", "invalid", "empty", "conflict"])
def test_schema_rejects_impossible_claims(case: str) -> None:
    with pytest.raises(ValidationError):
        InboundPhase.model_validate({**PHASES[case], "at": utcnow().isoformat(), "reason_label": "测试"})


async def test_receipt_for_second_part_cannot_fill_first_part_of_shorter_plan(logged_in: TestEnv) -> None:
    turn = new_id("turn")
    for total in (1, 2):
        await diag.publish_inbound(
            scope="sample", event_id=f"plan{total}", channel="onebot", is_group=False, turn_id=turn,
            status="delivery_unknown", reason="delivery_uncertain", parts_sent=0, parts_total=total,
        )
    async with session_scope() as session:
        operation = new_id("op")
        session.add(Operation(id=operation, actor_id=logged_in.settings.actor_id, kind="delivery", state="succeeded"))
        session.add(IdempotencyKey(
            id=new_id("idem"), scope="delivery_part", key=f"plan_{turn}:2", result_ref=operation,
        ))
        session.add(DeliveryReceiptRow(id=new_id("rcpt"), operation_id=operation, channel="onebot", state="sent"))
    response = await logged_in.client.get(URL)
    phases = [row["current"] for row in response.json()["items"]]
    assert {(p["parts_total"], p["parts_sent"], p["status"]) for p in phases} == {
        (1, 0, "delivery_unknown"), (2, 1, "delivery_unknown"),
    }
