"""Bounded source correction and precision control with an actual consolidation job."""

from __future__ import annotations

import json

import pytest
from sqlalchemy import select, update

from ling import worker
from ling.domains.memory.gist_proposal import validate_proposal
from ling.infra.db import session_scope
from ling.infra.models import MemoryGist, MemoryGistBatch, Message, utcnow
from tests.integration.conftest import TestEnv
from tests.integration.test_memory_gists import Router, latest, proposal, submit
from tests.integration.test_memory_policy import _new_session, _publish

pytestmark = pytest.mark.w0_web
PLACE = "今天刚到民宿，门口种了两棵桃树。"
REQUEST = "晾伞没有地方，怎样才能不弄湿木地板？"
SUMMARY = "在民宿里找一个不会滴到地板上的晾伞办法。"
INCOMPLETE = "刚到民宿，在想湿伞应该往哪儿放。"


def tentative(alias: str = "b") -> dict:
    return {"recent": {
        "topic": {"text": INCOMPLETE, "refs": [alias]},
        "open_questions": [{"text": "怎样保护地板？", "refs": [alias]}],
    }, "events": []}


def test_unsupported_scene_is_optional_but_primary_evidence_is_required() -> None:
    narrative = proposal("到住的地方时注意到了门外的树。")
    event = narrative["events"][0]
    event["title"]["text"] = "门口的果树"
    event["detail"] = {"text": "对方后来又提到晾伞。", "refs": ["a"]}
    inputs = {"a": PLACE, "b": "对方画了张纸条，后来又提到晾伞。"}
    # Short overlaps are insufficient to remove a supported narrative.
    event["detail"]["text"] = "另外画了张卡片。"
    result = validate_proposal(narrative, inputs, set())
    assert result.events[0].detail is None
    event["detail"]["refs"] = ["b"]
    assert validate_proposal(narrative, inputs, set()).events[0].detail
    with pytest.raises(ValueError, match="missing source"):
        validate_proposal(tentative(), {"a": PLACE, "b": REQUEST}, set())


@pytest.mark.parametrize("action", ["repair", "unchanged", "unknown", "retract"])
async def test_one_retry_only_for_missed_evidence(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, action: str,
) -> None:
    await _publish(logged_in, {"memory": {"gist_mode": "active"}})
    window = await _new_session(logged_in)
    await submit(logged_in, window, PLACE)
    await submit(logged_in, window, REQUEST)
    task = await latest()

    class Fixer(Router):
        async def stream(self, *args, **kwargs):
            if not self.calls:
                material = json.loads(kwargs["messages"][1].content)["messages"]
                self.aliases = {m["text"]: m["id"] for m in material if m["role"] == "user"}
                self.result = tentative(self.aliases[REQUEST])
            else:
                if action == "retract":
                    async with session_scope() as db:
                        await db.execute(update(Message).where(Message.text == PLACE).values(retracted_at=utcnow()))
                self.result = {"parts": [{
                    "text": INCOMPLETE if action == "unchanged" else SUMMARY,
                    "refs": [self.aliases[REQUEST]] if action == "unchanged" else (
                        ["z"] if action == "unknown" else [self.aliases[PLACE]]
                    ),
                }]}
            async for item in super().stream(*args, **kwargs):
                yield item

    fake = Fixer()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", fake)
    if action in {"unchanged", "unknown"}:
        with pytest.raises(RuntimeError, match="校验"):
            await worker.handle_memory_gist(task)
    else:
        await worker.handle_memory_gist(task)
    assert len(fake.calls) == 2
    assert fake.calls[1]["parts"] == [tentative(fake.aliases[REQUEST])["recent"]["topic"]]
    assert fake.calls[1]["messages"] == fake.calls[0]["messages"]
    async with session_scope() as db:
        batch = await db.get(MemoryGistBatch, task["batch_id"])
        if action == "repair":
            assert batch.recent["topic"] == SUMMARY
            assert len(batch.recent["refs"]) == 2 and batch.recent["questions"] == ["怎样保护地板？"]
            assert batch.processed == task["version"]
        else:
            assert not batch.recent and batch.processed < task["version"]


async def test_multiple_numbers_in_one_story_get_one_chance_to_simplify(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _publish(logged_in, {"memory": {"gist_mode": "active"}})
    window = await _new_session(logged_in)
    await submit(logged_in, window, "认养的树其实是052，502在隔壁，排队拿的83号没有用。以后写日记要把零写全。")

    class Simpler(Router):
        async def stream(self, *args, **kwargs):
            if not self.calls:
                self.result = proposal("对方养的是052号树，502是隔壁，83没用。")
                self.result["events"][0]["title"]["text"] = "树的编号"
            else:
                self.result = {"回忆": "记认养日记时树号写052。", "依据": ["a"]}
            async for item in super().stream(*args, **kwargs):
                yield item

    fake = Simpler()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", fake)
    await worker.handle_memory_gist(await latest())
    assert len(fake.calls) == 2 and "draft" in fake.calls[1]
    async with session_scope() as db:
        stored = (await db.scalars(select(MemoryGist))).one()
        assert "052" in stored.gist and "502" not in stored.gist and "83" not in stored.gist


def test_a_fixed_sentence_cannot_discard_a_dependency() -> None:
    from ling.domains.memory.gist_proposal import IncompleteEvidence

    material = {"a": PLACE, "b": REQUEST}
    with pytest.raises(IncompleteEvidence) as caught:
        validate_proposal(tentative(), material, set(), before_compaction=True)
    gap = caught.value
    assert str(gap) == "missing source"
    for output in ({}, {"parts": []}, {"parts": [tentative()["recent"]["topic"]] * 2}):
        with pytest.raises(ValueError):
            gap.corrected(output, material, set())
    fixed = gap.corrected({"parts": [{"text": SUMMARY, "refs": ["a"]}]}, material, set())
    assert set(fixed.recent.topic.refs) == {"a", "b"} and fixed.recent.topic.text == SUMMARY
