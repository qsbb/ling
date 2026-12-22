from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from ling.capabilities.embodiment import EmbodimentError, EmbodimentGateway, PresenceKind
from ling.kernel.live.room import next_speech


def test_no_opening_again_without_new_room_evidence():
    now = datetime.now(UTC)
    run = SimpleNamespace(id="run", created_at=now, runtime={"mode": "broadcast", "topic": "音乐"})
    jobs = []
    store = SimpleNamespace(add=jobs.append)
    next_speech(store, run, now=now)
    assert len(jobs) == 1  # first opportunity: the room has actually opened
    run.runtime.pop("speech")  # the model declined
    for i in range(1, 6):
        next_speech(store, run, now=now + timedelta(minutes=i))
    assert len(jobs) == 1
    run.runtime["queue"] = [
        {
            "id": "q",
            "account_ref": "p",
            "text": "换首歌吗",
            "at": (now + timedelta(minutes=6)).isoformat(),
        }
    ]
    next_speech(store, run, now=now + timedelta(minutes=6))
    assert len(jobs) == 2


def test_device_evidence_is_current_scoped_and_one_shot():
    gw = EmbodimentGateway()
    s = gw.start_session(subject_id="s", device_id="d", presence=PresenceKind.phone_call)
    gw.grant_perception(s.session_id, "microphone")
    old, _ = gw.begin_turn(s.session_id)
    kw = {"session_id": s.session_id, "turn_id": old}
    assert gw.accept_audio(**kw, sequence=0, is_final=False)
    assert gw.accept_audio(**kw, sequence=2, is_final=True)
    assert not gw.accept_audio(**kw, sequence=3, is_final=False)
    gw.interrupt_turn(s.session_id, old)
    with pytest.raises(EmbodimentError):
        gw.record_playback(**kw, played_ms=300, completed=True)
    tid, _ = gw.begin_turn(s.session_id)
    kw["turn_id"] = tid
    with pytest.raises(EmbodimentError):
        gw.record_playback(**kw, played_ms=300, completed=True)
    gw.offer_speech(**kw, text="听到了")
    first = gw.record_playback(**kw, played_ms=300, completed=True)
    assert gw.record_playback(**kw, played_ms=300, completed=True) == first
    with pytest.raises(EmbodimentError):
        gw.record_action_result(session_id=s.session_id, intent_id="unknown", executed=True)
    intent = gw.avatar_intent(session_id=s.session_id, action="nod")
    assert gw.record_action_result(
        session_id=s.session_id, intent_id=intent["intent_id"], executed=True
    )["executed"]


def test_old_comment_cannot_survive_reconnection_as_new_speech():
    now = datetime.now(UTC)
    run = SimpleNamespace(
        id="run",
        created_at=now - timedelta(minutes=2),
        runtime={
            "mode": "preview",
            "topic": "",
            "queue": [
                {
                    "id": "old",
                    "account_ref": "p",
                    "text": "快过期的弹幕",
                    "at": (now - timedelta(seconds=29)).isoformat(),
                }
            ],
        },
    )
    store = SimpleNamespace(add=lambda job: None)
    next_speech(store, run, now=now)
    pending = run.runtime["speech"]
    pending.update(phase="ready", text="已经生成", format="wav")
    assert datetime.fromisoformat(pending["expires_at"]) == now + timedelta(seconds=1)
    assert next_speech(store, run, now=now + timedelta(seconds=2)) is None
    assert "speech" not in run.runtime


def test_partial_stage_playback_is_not_a_completed_public_reply():
    from ling.kernel.live.room import settle_speech

    now = datetime.now(UTC)
    pending = {"id": "sp", "phase": "sent", "expires_at": (now + timedelta(seconds=20)).isoformat()}
    run = SimpleNamespace(
        state="live",
        deadline_at=now + timedelta(minutes=1),
        runtime={"speech": pending, "mode": "broadcast", "device_id": "room-device"},
    )
    settle_speech(run, speech_id="sp", state="interrupted", played_ms=100)
    assert run.runtime["last_playback"]["state"] == "interrupted"
    assert run.runtime["last_playback"]["played_ms"] == 100
    assert "interacted" not in run.runtime and not run.runtime.get("played_count")
    before = run.runtime.copy()
    settle_speech(run, speech_id="sp", state="completed", played_ms=100)
    assert run.runtime == before


def test_identical_named_viewers_can_be_chosen_from_one_batch_without_mixing_receipts():
    from ling.kernel.live.events import CustomEvent
    from ling.kernel.live.room import receive_event, settle_speech
    from ling.kernel.live.speech import select_public_reply

    now = datetime.now(UTC)
    run = SimpleNamespace(
        id="run",
        room_id="r",
        state="live",
        created_at=now,
        deadline_at=now + timedelta(minutes=2),
        runtime={"mode": "broadcast", "topic": ""},
    )
    for account in ["one", "two"]:
        event = CustomEvent(
            event_id="e" + account,
            kind="comment",
            room_id="r",
            session_id="run",
            occurred_at=now,
            text="你好",
            sender={"id": account, "name": "同名"},
        )
        assert receive_event(run, event, now=now) == "accepted"
    jobs = []
    store = SimpleNamespace(add=jobs.append)
    next_speech(store, run, now=now)
    offer = run.runtime["speech"]
    assert len(jobs) == 1 and len(offer["visible_comments"]) == 2 and run.runtime["queue"] == []
    text, target = select_public_reply('{"reply_to":2,"text":"你好呀"}', offer)
    assert (text, target["account_ref"]) == ("你好呀", "one")
    assert select_public_reply('{"reply_to":"同名","text":"错了"}', offer)[0] == ""
    assert select_public_reply('{"reply_to":1,"reply_to":2,"text":"错了"}', offer)[0] == ""
    offer.update(phase="sent", comment=target, text=text)
    settle_speech(run, speech_id=offer["id"], state="completed", played_ms=500)
    assert set(run.runtime["interacted"]) == {"one"}
    next_speech(store, run, now=now + timedelta(minutes=1))
    assert len(jobs) == 1
