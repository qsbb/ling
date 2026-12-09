"""Synthetic device only. No real accounts, credentials, screen reads or external calls."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from connectors.sdk.qq_contract import (
    ADD,
    APPLY,
    CONTACT,
    GROUP,
    READ,
    SET,
    VIDEO,
    VOICE,
    Assignment,
    Proof,
    decode,
)
from connectors.sdk.qq_host import Frame, perform

ACCOUNT = "10001"
TARGET = "22222"


class RecordedSurface:
    def __init__(self, frames):
        self.frames = list(frames)
        self.commands: list[str] = []

    def observe(self, task):
        return self.frames[0]

    def operate(self, task, frame, command):
        assert frame == self.frames[0]
        self.commands.append(command)
        self.frames.pop(0)
        return True


def task(action=APPLY, answer=None):
    target = "notification_sound" if action in {SET, READ} else TARGET
    args = (
        {"setting": target, **({"enabled": True} if action == SET else {})}
        if action in {READ, SET}
        else {"group_number" if action in {GROUP, APPLY} else "contact_number": target}
    )
    if answer:
        args["verification_answer"] = answer
    return Assignment(
        operation_id="op_test",
        ticket="tick_test",
        target=target,
        receiver=ACCOUNT,
        args=args,
        capability_id=action,
    )


@pytest.mark.parametrize(
    ("action", "expected", "code"),
    [
        (APPLY, "submitted", "group_pending"),
        (APPLY, "succeeded", "member_confirmed"),
        (ADD, "submitted", "contact_pending"),
        (VOICE, "submitted", "voice_ringing"),
        (VIDEO, "succeeded", "video_connected"),
        (SET, "succeeded", "setting_changed"),
        (APPLY, "denied", "application_rejected"),
        (APPLY, "failed", "application_expired"),
    ],
)
async def test_action_is_not_a_receipt(action, expected, code):
    t = task(action)
    ui = RecordedSurface(
        [
            Frame("ready", ACCOUNT, t.target, value=False),
            Frame("evidence", ACCOUNT, t.target, code, True),
        ]
    )
    proof = await perform(t, ui, AsyncMock(return_value=True))
    assert ui.commands == ["commit"]
    assert decode(t, proof, crossed=True)["status"] == expected


@pytest.mark.parametrize(
    ("action", "frame", "status", "code"),
    [
        (
            APPLY,
            Frame("form", ACCOUNT, TARGET, answer_needed=True),
            "waiting_human",
            "needs_answer",
        ),
        (APPLY, Frame("human"), "waiting_human", "personal_check"),
        (APPLY, Frame("result", "99999", TARGET), "denied", "scope_changed"),
        (APPLY, Frame("result", ACCOUNT, "88888"), "denied", "scope_changed"),
        (APPLY, Frame("unavailable"), "unsupported", "no_control"),
        (APPLY, Frame("evidence", ACCOUNT, TARGET, "already_member"), "observed", "already_member"),
        (APPLY, Frame("evidence", ACCOUNT, TARGET, "group_pending"), "observed", "group_pending"),
        (GROUP, Frame("ready", ACCOUNT, TARGET), "observed", "group_found"),
        (CONTACT, Frame("ready", ACCOUNT, TARGET), "observed", "contact_found"),
        (
            READ,
            Frame("ready", ACCOUNT, "notification_sound", value=False),
            "observed",
            "setting_observed",
        ),
        (
            SET,
            Frame("ready", ACCOUNT, "notification_sound", value=True),
            "observed",
            "setting_observed",
        ),
    ],
)
async def test_readback_or_handoff_does_not_click(action, frame, status, code):
    t = task(action)
    ui = RecordedSurface([frame])
    p = await perform(t, ui, AsyncMock(return_value=True))
    assert decode(t, p, crossed=False)["status"] == status and p.code == code
    assert not ui.commands


async def test_full_lookup_rechecks_each_step_and_no_resend_on_lost_receipt():
    t = task(answer="owner supplied")
    ui = RecordedSurface(
        [
            Frame("home", ACCOUNT),
            Frame("search", ACCOUNT),
            Frame("query_ready", ACCOUNT),
            Frame("result", ACCOUNT, TARGET),
            Frame("profile", ACCOUNT, TARGET),
            Frame("form", ACCOUNT, TARGET, answer_needed=True),
            Frame("ready", ACCOUNT, TARGET),
            Frame("unavailable"),
        ]
    )
    guard = AsyncMock(return_value=True)
    proof = await perform(t, ui, guard)
    assert ui.commands == [
        "open_lookup",
        "enter_target",
        "search_exact",
        "open_exact",
        "open_form",
        "enter_answer",
        "commit",
    ]
    assert [c.args for c in guard.await_args_list] == [(False,)] * 6 + [(True,)]
    assert decode(t, proof, crossed=True)["status"] == "unknown"


def test_proofs_are_typed_and_bound_to_account_target_action_and_stage():
    t = task()
    good = Proof(
        operation_id=t.operation_id,
        ticket=t.ticket,
        receiver=ACCOUNT,
        target=TARGET,
        code="member_confirmed",
    )
    assert decode(t, good, crossed=True)["status"] == "succeeded"
    for key, value in [
        ("operation_id", "other"),
        ("ticket", "other"),
        ("target", "33333"),
        ("receiver", "33333"),
        ("code", "setting_changed"),
        ("code", "generic_success"),
    ]:
        assert decode(t, good.model_copy(update={key: value}), crossed=True)["status"] == "unknown"
    assert decode(t, good, crossed=False)["status"] == "unknown"


@pytest.mark.parametrize(
    "question,personal", [("你是从哪里知道这个群的？", False), ("请输入短信验证码", True)]
)
async def test_only_the_group_question_label_is_returned_not_a_credential_field(question, personal):
    t = task(answer="never use this" if personal else None)
    ui = RecordedSurface([Frame("form", ACCOUNT, TARGET, answer_needed=True, question=question)])
    proof = await perform(t, ui, AsyncMock(return_value=True))
    out = decode(t, proof, crossed=False)
    assert out["status"] == "waiting_human" and not ui.commands
    if personal:
        assert out["evidence_type"] == "personal_check" and "data" not in out
    else:
        assert out["data"] == {
            "verification_question": question,
            "source": "untrusted_qq_form_label",
        }


async def test_setting_requires_changed_native_readback_even_when_remains_on_same_screen():
    t = task(SET)
    ui = RecordedSurface(
        [
            Frame("ready", ACCOUNT, t.target, value=False),
            Frame("ready", ACCOUNT, t.target, value=True),
        ]
    )
    proof = await perform(t, ui, AsyncMock(return_value=True))
    assert decode(t, proof, crossed=True)["evidence_type"] == "setting_changed" and ui.commands == [
        "commit"
    ]
